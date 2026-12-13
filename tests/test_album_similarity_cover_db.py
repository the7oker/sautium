"""The album page's similar albums admit a phantom album only when its analysis
covers its own tracklist but for at most 1–2 tracks, with at least two tracks
analysed unless it is analysed whole (B-395, the owner's rule; the design
session's word of 2026-12-11). The assignment pairs min(m, n) tracks, so a
phantom whose analysis is one stray track would score as that track alone.
Owned albums pass as they are, whatever their coverage. The gate runs before
the candidates' top-N cut, so a refused phantom frees its slot.

Against a real PostgreSQL — a throwaway database built from the migrations.
Every analysed track lies at cosine 0.9 to one axis on an axis of its own, so
each pair of tracks is at 0.81 and every album is a neighbour of the source;
the only thing that decides the list is the gate. Skipped without a cluster."""

import itertools
import math
import sys
import uuid
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")

import psycopg2.pool  # noqa: E402

DIM = 512
_axes = itertools.count(1)


def _vec() -> str:
    v = [0.0] * DIM
    v[0], v[next(_axes)] = 0.9, math.sqrt(1.0 - 0.81)
    return "[" + ",".join(repr(x) for x in v) + "]"


# album → (owned, tracklist length, analysed tracks). An owned album's files
# are its tracklist here; OWNED_LISTED gives it a longer canonized tracklist
# besides, which the gate must not read.
ALBUMS = {
    "Source":           (True, 4, 4),
    "Stray":            (False, 8, 1),   # one analysed track of eight: refused
    "Two Short":        (False, 6, 4),   # missing 2: admitted
    "One Short":        (False, 5, 4),   # missing 1: admitted
    "Three Short":      (False, 6, 3),   # missing 3: refused
    "Single":           (False, 1, 1),   # a one-track record, whole: admitted
    "Short Whole":      (False, 2, 2),   # a short record, whole: admitted
    "Short Stray":      (False, 3, 1),   # missing 2, but one track stands for three: refused
    "Owned Thin":       (True, 6, 1),    # owned, one track analysed: unchanged
}
OWNED_LISTED = {"Owned Thin": 10}
ADMITTED = {"Two Short", "One Short", "Single", "Short Whole", "Owned Thin"}


@pytest.fixture(scope="module")
def library(scratch_dsn):
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    cur = conn.cursor()
    model = str(uuid.uuid4())
    cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, 'clap-test', %s)",
                (model, DIM))
    ids = {}
    for title, (owned, listed, analysed) in ALBUMS.items():
        album = str(uuid.uuid4())
        ids[title] = album
        cur.execute("INSERT INTO albums (id, title) VALUES (%s, %s)", (album, title))
        variant = None
        if owned:
            cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, %s) "
                        "RETURNING id", (album, f"/lib/{title}"))
            variant = cur.fetchone()[0]
        tracks = []
        for k in range(1, max(listed, OWNED_LISTED.get(title, 0)) + 1):
            tid = str(uuid.uuid4())
            tracks.append(tid)
            cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (tid, f"{title} {k}"))
            if owned and k <= listed:
                cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path, "
                            "file_format, track_number, duration_seconds) "
                            "VALUES (%s, %s, %s, 'FLAC', %s, 200)",
                            (tid, variant, f"/lib/{title}/{k}.flac", k))
            if not owned or title in OWNED_LISTED:
                cur.execute("INSERT INTO album_tracks (album_id, track_id, position) "
                            "VALUES (%s, %s, %s)", (album, tid, k))
            if k <= analysed:
                cur.execute("INSERT INTO embeddings (vector, model_id, track_id, analysis_version) "
                            "VALUES (%s::vector, %s, %s, 2)", (_vec(), model, tid))
    conn.close()
    return ids


@pytest.fixture
def similar(scratch_dsn, library, monkeypatch):
    import album_similarity
    import db_pool
    pool = psycopg2.pool.ThreadedConnectionPool(1, 2, dsn=scratch_dsn)
    monkeypatch.setattr(db_pool, "_pool", pool)
    titles = {v: k for k, v in library.items()}

    def run():
        return {titles[r["similar_album_id"]] for r in album_similarity.compute_similar(library["Source"], True)}
    yield run
    pool.closeall()


def test_a_phantom_is_a_neighbour_only_when_its_analysis_covers_its_tracklist(similar):
    assert similar() == ADMITTED


def test_a_refused_phantom_frees_its_candidate_slot(similar, monkeypatch):
    """Three Short's three analysed tracks out-hit Single's and Owned Thin's
    one each: cut after the gate, the five admitted albums fill five slots."""
    import album_similarity
    monkeypatch.setattr(album_similarity, "TOP_N_CANDIDATES", len(ADMITTED))
    assert similar() == ADMITTED
