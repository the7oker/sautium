"""
Audio-similar albums via CLAP track embeddings — computed per view, no cache.

Two-stage retrieval:

  1. Candidate generation (recall): per-track CLAP KNN over the existing
     `embeddings` HNSW index, aggregated to albums by hit count.
  2. Rerank (precision): treat each album as a *set* of track vectors and
     score a candidate by the optimal one-to-one assignment (Hungarian) of its
     tracks to the source album's tracks. One-to-one matching makes the
     many-to-one "collapse" failure of mean/Chamfer scoring structurally
     impossible (a homogeneous album's tracks cannot all latch onto a single
     track of a diverse candidate).

The old `similar_albums` read-through cache is gone: it fossilised (new rips
never joined old albums' neighbour lists) and silently went stale-space when
the embedding methodology changed (the 2026-07 mean flip served pre-flip
neighbours until manually flushed). A fresh compute is ~0.3s — an async shelf
absorbs that. Track CLAP vectors are L2-normalized at generation time, so
`A @ B.T` is the cosine matrix.
"""

import logging

import numpy as np
import psycopg2.extras
from scipy.optimize import linear_sum_assignment

from db_pool import transaction

logger = logging.getLogger(__name__)

# Album → its track ids, covering BOTH owned albums (files here or held at an
# HQPlayer, via owned_files/album_variants) AND phantom albums (the album_tracks
# tracklist, no files). Lets audio similarity work for previewed-and-enriched
# phantom albums too — a phantom source finds owned neighbours just like an
# owned source does.
_ALBUM_TRACKS_SQL = """
    SELECT av.album_id, mf.track_id
    FROM owned_files mf
    JOIN album_variants av ON av.id = mf.album_variant_id
    UNION
    SELECT atr.album_id, atr.track_id
    FROM album_tracks atr
"""

# Candidate generation: PER_TRACK_K neighbours per source track, capped to
# TOP_N_CANDIDATES distinct albums by hit count before the assignment rerank.
# TOP_K neighbours are cached per album.
PER_TRACK_K = 30
TOP_N_CANDIDATES = 50
# A phantom album is a candidate only when its analysed tracks cover its own
# tracklist but for at most this many positions, and are at least two unless
# the record is analysed whole (the owner's rule, B-395): the assignment pairs
# min(m, n) tracks, so a phantom whose analysis is one stray track (often one
# it shares with another album) would score as that track alone. An absolute
# count, not a share of the tracklist: on the master's data the two differ only
# on tracklists of 21+ tracks.
MAX_UNANALYSED_PHANTOM_TRACKS = 2
# Cache more than we display so the same-artist toggle and similarity floor
# stay free query-layer knobs (no recompute) even for prolific artists whose
# own albums fill the top of the list.
TOP_K = 40


def _parse_vec(text: str) -> np.ndarray:
    """psycopg2 returns pgvector columns as the literal text '[a,b,...]'."""
    return np.fromstring(text[1:-1], sep=",", dtype=np.float32)


def _load_album_vectors(cur, album_ids) -> dict[str, np.ndarray]:
    """{album_id: ndarray[m,512]} — one row per (album, track). A track has a
    single CLAP embedding, so DISTINCT ON dedupes multi-variant duplicates."""
    cur.execute(
        f"""
        SELECT DISTINCT ON (m.album_id, e.track_id)
               m.album_id::text AS album_id, e.vector AS vector
        FROM embeddings e
        JOIN ({_ALBUM_TRACKS_SQL}) m ON m.track_id = e.track_id
        WHERE m.album_id = ANY(%(ids)s::uuid[])
        ORDER BY m.album_id, e.track_id
        """,
        {"ids": [str(a) for a in album_ids]},
    )
    grouped: dict[str, list[np.ndarray]] = {}
    for row in cur.fetchall():
        grouped.setdefault(row["album_id"], []).append(_parse_vec(row["vector"]))
    return {aid: np.vstack(vecs) for aid, vecs in grouped.items()}


def _candidate_albums(cur, album_id, phantoms: bool) -> list[str]:
    """Per-track CLAP KNN → candidate albums ranked by hit count (self excluded),
    a phantom one only when its analysis covers its tracklist — and none
    while `phantoms` is false: the KNN walks the owner's tracks alone and
    the albums are his.

    The LATERAL k-NN is a parameterized `ORDER BY vector <=> :v LIMIT k` per
    source track, which pgvector serves from the HNSW index on `embeddings`.
    The owner's gate sits inside it, and hnsw.iterative_scan (compute_similar)
    walks the graph on past the rows it refuses — never a filter after the
    LIMIT, which leaves a handful of his among the phantom neighbours.
    """
    cur.execute(
        f"""
        WITH src AS (
            SELECT DISTINCT e.track_id, e.vector
            FROM embeddings e
            JOIN ({_ALBUM_TRACKS_SQL}) m ON m.track_id = e.track_id
            WHERE m.album_id = %(id)s::uuid
        ),
        hits AS (
            SELECT cm.album_id, COUNT(*) AS hits
            FROM src
            CROSS JOIN LATERAL (
                SELECT e2.track_id
                FROM embeddings e2
                WHERE e2.track_id <> src.track_id
                  AND (%(phantoms)s OR EXISTS (SELECT 1 FROM owned_files own
                                               WHERE own.track_id = e2.track_id))
                ORDER BY e2.vector <=> src.vector
                LIMIT %(k)s
            ) nn
            CROSS JOIN LATERAL (
                -- Per-hit album lookup, both bridges index-probed per row. The old
                -- `JOIN (owned UNION phantom)` forced the planner to materialize
                -- and dedup-sort the whole 3.5M-row union (143MB on disk, ~1.7s)
                -- before merging with a few hundred hits.
                SELECT DISTINCT x.album_id FROM (
                    SELECT av.album_id FROM owned_files mf
                    JOIN album_variants av ON av.id = mf.album_variant_id
                    WHERE mf.track_id = nn.track_id
                    UNION ALL
                    SELECT atr.album_id FROM album_tracks atr
                    WHERE %(phantoms)s AND atr.track_id = nn.track_id
                ) x
            ) cm
            WHERE cm.album_id <> %(id)s::uuid
            GROUP BY cm.album_id
        )
        -- The coverage gate (B-395) runs once per candidate album and before
        -- the top-N cut, so a phantom it refuses frees its slot. An owned album
        -- passes as it is; a phantom's tracklist is its album_tracks, the one
        -- bridge that reaches it. A single analysed track never stands for a
        -- longer record (the stray track), while a record analysed whole
        -- passes at any length — a one-track album included.
        SELECT h.album_id::text AS album_id
        FROM hits h
        WHERE EXISTS (SELECT 1 FROM album_variants av
                      JOIN owned_files f ON f.album_variant_id = av.id
                      WHERE av.album_id = h.album_id)
           OR (SELECT cov.listed - cov.analysed <= %(max_missing)s
                      AND (cov.analysed >= 2 OR cov.analysed = cov.listed)
               FROM (SELECT COUNT(*) AS listed,
                            COUNT(*) FILTER (WHERE EXISTS (
                                SELECT 1 FROM embeddings e
                                WHERE e.track_id = atr.track_id)) AS analysed
                     FROM album_tracks atr
                     WHERE atr.album_id = h.album_id) cov)
        ORDER BY h.hits DESC
        LIMIT %(n)s
        """,
        {"id": str(album_id), "k": PER_TRACK_K, "n": TOP_N_CANDIDATES,
         "max_missing": MAX_UNANALYSED_PHANTOM_TRACKS, "phantoms": phantoms},
    )
    return [r["album_id"] for r in cur.fetchall()]


def _assignment_score(a: np.ndarray, b: np.ndarray) -> float:
    """Mean cosine of the optimal one-to-one track pairing (assignment over
    min(m, n) pairs).

    Length-agnostic by design: similarity is how well an album's tracks pair
    with their best counterparts, *not* penalised for the other album having
    more tracks. Normalising by max(m, n) instead crushes catalogues like
    Klaus Schulze's, where albums range from 2 long pieces to many short ones —
    a 2-track album could never score above 2/6 against a 6-track sibling.
    """
    m = a @ b.T
    rows, cols = linear_sum_assignment(-m)
    score = float(m[rows, cols].mean())
    return max(0.0, min(1.0, score))


def compute_similar(album_id, phantoms: bool) -> list[dict]:
    """Top-K audio-similar albums for `album_id` (computed, not persisted);
    `phantoms` false (the place's switch), the owner's albums alone.

    Returns ``[{"similar_album_id", "score"}]`` desc. Empty when the album has
    no CLAP embeddings yet (so the caller can retry once it's analysed).
    """
    with transaction(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        source = _load_album_vectors(cur, [album_id]).get(str(album_id))
        if source is None:
            return []
        if not phantoms:
            # SET LOCAL: the transaction's end takes it back before the
            # connection returns to the pool
            cur.execute("SET LOCAL hnsw.iterative_scan = relaxed_order")
        candidate_ids = _candidate_albums(cur, album_id, phantoms)
        if not candidate_ids:
            return []
        candidate_vecs = _load_album_vectors(cur, candidate_ids)

    scored = [
        {"similar_album_id": cid, "score": _assignment_score(source, candidate_vecs[cid])}
        for cid in candidate_ids
        if cid in candidate_vecs
    ]
    scored.sort(key=lambda r: r["score"], reverse=True)
    return scored[:TOP_K]
