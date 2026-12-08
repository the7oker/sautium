"""
Shared sync SQL queries for Sautium.

Framework-agnostic module: takes a psycopg2 connection, returns dicts.
Used by both the aiohttp P2P sync server and the FastAPI backend.
"""

import base64
import hashlib
import json
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Callable, Optional
from uuid import UUID

import psycopg2.extras

from desktop.p2p import record_sig, slice_trust
from desktop.p2p.bloom import BloomFilter

logger = logging.getLogger(__name__)

# Sync-protocol capabilities advertised on /health. Peers pick pull categories
# by this list: "segments" = this node serves per-track segment bundles
# (pull category `segments`, seals on the wire) — the one way audio
# analysis travels: the unsealed mean-vector pull is gone (2026-11-03), so a
# peer without the capability is asked for no audio at all. Mirrored by the
# FastAPI backend (backend/routers/sync.py SYNC_CAPABILITIES) — keep in step.
CAPABILITIES = ["segments", "carry", "holdings", "carry-filters"]

# A track bundle is K=12..24 vectors, each ~2.7KB base64 + ~1.3KB proof —
# segments pulls get a tighter per-request cap than plain-row categories.
SEGMENTS_MAX_UUIDS = 500

# Push-seeding ("carry"): audio analysis, because it is the one layer with
# no external source — GPU work dies with an unreachable node unless someone
# carries it. The artist layer was carried at first and dropped 2026-08-03
# (reproducible from Last.fm by name, and importing similars minted stub
# artists straight into the carrier's phantom-canon feed).
#
# v4 (2026-08-07, Валерій's design): the offer round speaks RECORDING
# MBIDs, the transfer speaks track UUIDs, and the carrier answers only
# with uuids that ALREADY EXIST in its base — its phantom catalogue (~20×
# owned, grown organically from its own discovery graph) IS the taste
# profile, so nothing lands that the carrier would never care about. The
# double key buys both guarantees at once: an MBID exists only for
# canonized material, and a uuid match means the author's seal (which
# binds the track uuid) survives re-serve intact. The two mismatch
# classes die silently on the right side: same-name-different-recording
# is cut by the MBID round; same-recording-different-name never leaves
# the pusher (it holds no such uuid). The v3 structural transport
# (albums / tracks / album_tracks / artist_mbids categories, the
# identity-recompute functions, their importers) is DELETED, not dormant
# — git history has it. The album/album_track seals went 2026-12-08
# (CARRY-BY-ID-1) with the pusher's album condition, their one reader; the
# artist_mbids seal layer went with its transport — the canon-primary gate
# reads confidence, not a signature.
CARRY_CATEGORIES = ("segments", "audio_features", "instruments", "track_mbids")
# Recordings per offer request — an offer is 16 bytes per recording
# against ~46 KB to push one track blind.
CARRY_MAX_TRACKS = 500
# Foreign tracks a node holds by default (~92 MB at the measured size).
# Mirrors "sync.carry_limit" in backend/routers/settings.py _DEFAULTS — used
# when the row has never been written, so a node that nobody configured still
# carries. Push-seeding that were opt-in would simply never happen.
CARRY_DEFAULT_BUDGET = 2000

# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------

def db_query(conn, sql: str, params=None) -> list[dict]:
    """Execute SQL and return list of dicts using RealDictCursor."""
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(sql, params)
        return [dict(row) for row in cur.fetchall()]


def _uuid_list(rows: list[dict], column: str) -> list[str]:
    """Extract a column from query rows as a list of UUID strings."""
    return [str(row[column]) for row in rows]


def _serialize_row(row: dict) -> dict:
    """Convert non-JSON-serializable types in a row dict."""
    out = {}
    for k, v in row.items():
        if isinstance(v, datetime):
            out[k] = v.isoformat()
        elif hasattr(v, "__str__") and not isinstance(
            v, (str, int, float, bool, list, dict, type(None))
        ):
            out[k] = str(v)
        else:
            out[k] = v
    return out


def _parse_vector(vec_text: str) -> list[float]:
    """Parse pgvector text representation '[0.1,0.2,...]' to list of floats."""
    return json.loads(vec_text)


# ---------------------------------------------------------------------------
# Inventory
# ---------------------------------------------------------------------------

EMPTY_INVENTORY = {"tracks": [], "embeddings": [], "audio_features": [], "instruments": []}


# Rows the sync protocol will hand out: sealed ones. The inventory and the
# holdings filter must draw from the same population, or a filter hit would
# be a promise the inventory then breaks.
_SIGNED = "signature IS NOT NULL AND batch_root IS NOT NULL"

# What this node HOLDS of a track's analysis: its own (a first-hand source),
# or what an author sealed. The sync's planner asks for no held record, its
# importers replace none, the carry admits none and the gap sets count none
# as a gap — one rule, so nothing is pulled only to be dropped; the one
# exception, a record of a newer methodology over an imported one of an
# older, is KEPT_RECORD's, read by the planner and the importers alike. An imported
# record whose seal a shed removed (a rename, a merge) is held by nobody: it
# is served to no peer and signed by nobody here, so its author's sealed
# version replaces it as it would fill a gap. A mean without segments under
# no first-hand source is a gap too. A grid linked to no source on a track
# with an elected analysis-source file is held: a legacy grid of its own,
# which the analysis pass re-derives from that file (its pending predicate
# takes an unlinked analysis) — a peer's grid in its place would stay there
# wherever enrichment.reanalyze_imported is off. A copy that is away counts:
# away is never gone (ROOT-1), and its pass reads the file once it is back.
# A track held only at an HQPlayer's library has no file a pass reads. Row-level, over embeddings `e` and
# a record table `a` (audio_features, track_instruments), each LEFT JOINed to analysis_sources `s`.
HELD_EMBEDDING = """((s.id IS NOT NULL AND NOT s.imported)
     OR (EXISTS (SELECT 1 FROM embedding_segments es WHERE es.embedding_id = e.id)
         AND (NOT EXISTS (SELECT 1 FROM embedding_segments es
                           WHERE es.embedding_id = e.id AND es.signature IS NULL)
              OR (s.id IS NULL
                  AND EXISTS (SELECT 1 FROM media_files f
                               WHERE f.track_id = e.track_id AND f.is_analysis_source)))))"""
HELD_RECORD = "(a.signature IS NOT NULL OR (s.id IS NOT NULL AND NOT s.imported))"
# What an import of a record of methodology {v} never replaces: this node's
# own record, or a sealed one of a methodology no older. So an imported
# record of a newer methodology replaces an imported one of an older —
# never a first-hand one — and the planner asks for no record the importer
# would drop. Row-level, as HELD_RECORD.
KEPT_RECORD = ("((s.id IS NOT NULL AND NOT s.imported)"
               " OR (a.signature IS NOT NULL AND a.analysis_version >= {v}))")
# The same per track, the track's uuid expression formatted in as {t}.
HOLDS_SEGMENTS = f"""EXISTS (SELECT 1 FROM embeddings e
                        LEFT JOIN analysis_sources s ON s.id = e.analysis_source_id
                        WHERE e.track_id = {{t}} AND {HELD_EMBEDDING})"""
HOLDS_FEATURES = f"""EXISTS (SELECT 1 FROM audio_features a
                        LEFT JOIN analysis_sources s ON s.id = a.analysis_source_id
                        WHERE a.track_id = {{t}} AND {HELD_RECORD})"""
HOLDS_INSTRUMENTS = f"""EXISTS (SELECT 1 FROM track_instruments a
                        LEFT JOIN analysis_sources s ON s.id = a.analysis_source_id
                        WHERE a.track_id = {{t}} AND {HELD_RECORD})"""


# A served segment bundle's identity as an asker can hold it before pulling
# it: md5 over each sealed segment's signature and batch root, in segment
# order — any change of the bundle, its author, its analysis or its timestamp
# changes it. The inventory serves it (SQL) and the importer computes it from
# what it was handed (seals_digest): a bundle the gate refused is not asked
# for again while its digest stands (desktop/sync_client.py, sync_refusals).
_SEGMENTS_DIGEST = ("md5(string_agg(es.signature || es.batch_root, ''"
                    " ORDER BY es.segment_index, es.signature COLLATE \"C\"))")


def seals_digest(seals) -> Optional[str]:
    """The digest of (index, signature, batch root) seals as the inventory
    computes it, or None when there is none to digest."""
    seals = sorted(seals)
    if not seals:
        return None
    return hashlib.md5("".join(sig + root for _i, sig, root in seals).encode("ascii")).hexdigest()


def get_inventory(conn, track_uuids: list[str]) -> dict:
    """
    What analysis this node serves for the given track UUIDs, and nothing
    else: the asker uses an inventory to plan its pulls, so it learns only
    what a pull would hand it — never which of its tracks exist here as rows
    without analysis (a probe could otherwise map this node's catalogue, the
    phantom tracks its history and its browsing minted among them).

    Returns category -> list, every list drawn from sealed records: the
    versioned categories as [uuid, analysis_version, sealed segment count]
    triples (embeddings, only those with a sealed segment) and [uuid,
    analysis_version] pairs (audio_features, instruments), so peers can
    re-pull rows produced by an older analysis methodology — existence alone
    never delivers upgrades; `tracks` is the asked uuids any of them names.
    The segment count lets a peer see how dense this node's grid is
    (densification / "deepen analysis" planning). An embeddings row ends
    with the digest of its bundle's seals (since 2026-12-01): an asker whose
    gate refused that bundle asks for it no more (an asker older than that
    reads the leading fields alone).

    Lyrics are deliberately NOT part of the protocol (2026-07-11): the one
    category that is verbatim copyrighted text — every node fetches its own
    from the public sources. The Last.fm-fetched layer (bios, tags,
    similars, track stats, genre descriptions) left it 2026-09-19 for the
    same kind of reason: Last.fm's API terms do not allow redistributing
    its answers, so every node fetches its own by name.
    """
    if not track_uuids:
        return dict(EMPTY_INVENTORY)
    q = lambda sql: db_query(conn, sql, [track_uuids])

    embeddings = [
        [r["track_id"], r["v"], r["segs"], r["seals"]] for r in
        q(f"""SELECT e.track_id::text AS track_id,
                    MAX(e.analysis_version) AS v, COUNT(es.id) AS segs,
                    {_SEGMENTS_DIGEST} AS seals
             FROM embeddings e
             JOIN embedding_segments es ON es.embedding_id = e.id
                   AND es.signature IS NOT NULL AND es.batch_root IS NOT NULL
             WHERE e.track_id = ANY(%s::uuid[])
             GROUP BY e.track_id""")
    ]
    records = {}
    for category, table in (("audio_features", "audio_features"),
                            ("instruments", "track_instruments")):
        records[category] = [
            [r["track_id"], r["analysis_version"]] for r in
            q(f"""SELECT track_id::text AS track_id, analysis_version
                  FROM {table} WHERE track_id = ANY(%s::uuid[])
                    AND {_SIGNED}""")
        ]
    served = {row[0] for rows in (embeddings, *records.values()) for row in rows}
    return {"tracks": sorted(served), "embeddings": embeddings, **records}


# ---------------------------------------------------------------------------
# Holdings filter — the compressed inventory (P2P_NETWORK.md § Holdings filter)
# ---------------------------------------------------------------------------
# A node with millions of phantom gaps cannot ask every peer about all of
# them (306 inventory requests per peer per run at the master's size). The
# peer publishes instead: Bloom filters over the track uuids it HOLDS
# analysis for — `tracks` its segments or sealed features, `instruments` its
# sealed instruments, what its inventory serves — sized by its holdings,
# never by anyone's gaps. The asker
# tests its gaps locally, each against the filter of what it wants, and asks
# the exact inventory only about the hits: a track whose one gap is its
# instruments, which most peers holding its segments never made, costs a
# test of the second filter, not an inventory request every run. Built in
# memory when the holdings version moved (checked at most every
# _HOLDINGS_RECHECK_S), served from memory otherwise; a caller that already
# has the current version gets a stub, no bits. (Until 2026-09-19 a second
# filter named the artists with sealed bios/tags/similars — that layer is
# node-local now.)

HOLDINGS_FPR = 0.01
_HOLDINGS_RECHECK_S = 300

_holdings_lock = threading.Lock()
_holdings: dict = {"checked_at": 0.0, "version": None, "payload": None,
                   "tracks_n": 0, "instruments_n": 0}

_HOLDINGS_TRACKS_SQL = f"""
    SELECT e.track_id::text FROM embeddings e
      LEFT JOIN analysis_sources s ON s.id = e.analysis_source_id
     WHERE {HELD_EMBEDDING}
    UNION SELECT track_id::text FROM audio_features WHERE {_SIGNED}"""
_HOLDINGS_INSTRUMENTS_SQL = f"""
    SELECT track_id::text FROM track_instruments WHERE {_SIGNED}"""


def holdings_version(conn) -> str:
    """Moves whenever a contributing table's row count or latest updated_at
    moves, or the seals do — a grid held only while it is sealed (a shed
    unseals segments and touches no embeddings row): the unsealed segments
    are counted from their partial index; a shed of a record's seal moves
    its row's updated_at. One scan per table, so it is checked on a timer,
    not per request."""
    row = db_query(conn, f"""
        SELECT (SELECT count(*) FROM embeddings) AS e,
               (SELECT count(*) FROM audio_features WHERE {_SIGNED}) AS af,
               (SELECT count(*) FROM embedding_segments WHERE signature IS NULL) AS unsealed,
               (SELECT count(*) FROM track_instruments WHERE {_SIGNED}) AS ti,
               GREATEST((SELECT max(updated_at) FROM embeddings),
                        (SELECT max(updated_at) FROM audio_features),
                        (SELECT max(updated_at) FROM track_instruments)) AS latest
    """)[0]
    counts = [int(row[k]) for k in ("e", "af", "unsealed", "ti")]
    latest = int(row["latest"].timestamp()) if row["latest"] else 0
    return ".".join(str(n) for n in counts) + f".{latest}"


def _stream_uuids(conn, sql: str):
    # A holdable server-side cursor: both peer surfaces run autocommit
    # connections, and a plain cursor would pull millions of rows into the
    # client at once.
    with conn.cursor(name="sautium_holdings", withhold=True) as cur:
        cur.itersize = 50_000
        cur.execute(sql)
        for (uid,) in cur:
            yield uid


def _build_filter(conn, sql: str) -> BloomFilter:
    # Sized by the exact distinct count — the per-table row counts in the
    # version are a poor bound (one track sits in both tables), and an
    # oversized filter is wasted bytes for every peer that fetches it. One
    # extra pass over the union, on rebuild only.
    capacity = db_query(conn, f"SELECT count(*) AS n FROM ({sql}) u")[0]["n"]
    bf = BloomFilter.sized(max(int(capacity), 1000), HOLDINGS_FPR)
    bf.update(_stream_uuids(conn, sql))
    return bf


def get_holdings(conn, have: Optional[str] = None) -> dict:
    """The holdings payload: {"version", "tracks": filter, "instruments":
    filter}. `have` is the version the caller already holds — an unchanged
    one answers {"version", "unchanged": true}."""
    with _holdings_lock:
        now = time.monotonic()
        if (_holdings["payload"] is None
                or now - _holdings["checked_at"] > _HOLDINGS_RECHECK_S):
            version = holdings_version(conn)
            if version != _holdings["version"]:
                t0 = time.monotonic()
                tracks = _build_filter(conn, _HOLDINGS_TRACKS_SQL)
                instruments = _build_filter(conn, _HOLDINGS_INSTRUMENTS_SQL)
                _holdings.update(
                    version=version, tracks_n=tracks.n, instruments_n=instruments.n,
                    payload={"version": version, "tracks": tracks.to_dict(),
                             "instruments": instruments.to_dict()},
                )
                logger.info(
                    f"Holdings filter rebuilt: {tracks.n} tracks + "
                    f"{instruments.n} with instruments, "
                    f"{(len(tracks.bits) + len(instruments.bits)) // 1024} KB, "
                    f"{time.monotonic() - t0:.1f}s"
                )
            _holdings["checked_at"] = now
        if have and have == _holdings["version"]:
            return {"version": _holdings["version"], "unchanged": True}
        return _holdings["payload"]


def holdings_summary() -> Optional[dict]:
    """Version and count for /health, from memory only — never builds.
    The asker prices "fetch the filter" against "send my gaps" with it;
    None until the first holdings request built the filter."""
    if _holdings["payload"] is None:
        return None
    return {"version": _holdings["version"], "tracks": _holdings["tracks_n"],
            "instruments": _holdings["instruments_n"]}


def split_engaged(conn, artist_uuids: list[str]) -> tuple[list[str], list[str]]:
    """Partition artists into the ENGAGED core — an owned file (here, or in
    the library of the HQPlayer the node drives: owned_files) or a
    completed, unskipped listen — asked of every peer in full, and the
    phantom bulk, asked through the holdings filter."""
    if not artist_uuids:
        return [], []
    rows = db_query(conn, """
        SELECT DISTINCT ta.artist_id::text AS artist_uuid
          FROM track_artists ta
         WHERE ta.artist_id = ANY(%s::uuid[])
           AND (EXISTS (SELECT 1 FROM owned_files f
                         WHERE f.track_id = ta.track_id)
                OR EXISTS (SELECT 1 FROM listening_history lh
                            WHERE lh.track_id = ta.track_id
                              AND lh.completed AND NOT lh.skipped))""",
        [artist_uuids])
    engaged = {r["artist_uuid"] for r in rows}
    return ([a for a in artist_uuids if a in engaged],
            [a for a in artist_uuids if a not in engaged])


# ---------------------------------------------------------------------------
# Pull handlers
# ---------------------------------------------------------------------------

# Beside `batches`, every sealed payload carries an `authors` map (BIRTH-SYNC
# slice 2): for each author its seals name, the author's birth certificate in
# a slice entry's form (slice_trust.author_entries) — what lets a node that
# never meets the author witness it as a `carried` sighting
# (desktop/p2p/witness.py). `own` is this node's own (certificate, proof),
# passed by a server for the records it authored itself. Older peers ignore
# the field.

def _pull_simple(conn, category: str, sql: str, uuids: list[str],
                 post_process=None, own=None) -> dict:
    """Common handler for the sealed plain-row categories.

    Every SELECT here MUST carry the four seal columns plus fetched_at, and
    every row MUST arrive with the signing_batches rows its root names —
    a seal the importer cannot check is a seal it has to drop, and a record
    that arrives unsealed is a record nobody can be held to. The launcher
    used to serve these categories payload-only, which silently stripped
    authorship from everything a peer pulled from it.

    Rows without a seal are not served at all (see _SEALED_ONLY)."""
    if not uuids:
        return {"category": category, "items": [], "batches": {}, "authors": {}}
    rows = db_query(conn, sql, [uuids])
    items = [_serialize_row(r) for r in rows]
    if post_process:
        items = [post_process(item) for item in items]
    roots = {i["batch_root"] for i in items if i.get("batch_root")}
    return {"category": category, "items": items,
            "batches": _batches_map(conn, roots),
            "authors": slice_trust.author_entries(
                conn, {i.get("author_pubkey") for i in items}, own)}


# Appended to every enrichment SELECT: unsigned rows never leave this node.
# Distributing a claim nobody signed makes the network unable to attribute —
# and the seal columns are NULLed by the seal-guard trigger the moment a
# payload column changes, so "has a signature" also means "unmodified".
_SEALED_ONLY = " AND {t}.signature IS NOT NULL AND {t}.batch_root IS NOT NULL"


def _provenance_item(r: dict):
    """Nested provenance payload from p_-prefixed LEFT JOIN columns; None for
    rows not linked to an analysis_sources row (unlinked legacy rows).

    Carries the material declaration the signature commits to, and nothing
    that describes the author's copy of it — see the same function in
    backend/routers/sync.py for why provider_id/sample_rate/bit_depth are held
    back. None of the three is part of the signed payload."""
    if r.get("p_chromaprint") is None:
        return None
    return {
        "chromaprint": r["p_chromaprint"],
        "duration_seconds": r["p_duration_seconds"],
        "grid_version": r["p_grid_version"],
        "is_lossless": r["p_is_lossless"],
    }


_PROVENANCE_COLS = """s.chromaprint AS p_chromaprint,
                      s.duration_seconds AS p_duration_seconds,
                      s.grid_version AS p_grid_version,
                      s.is_lossless AS p_is_lossless"""


def _batches_map(conn, roots: set) -> dict:
    """signing_batches rows for the referenced Merkle roots, serialized so the
    importer can verify the Worker timestamp: worker_date is re-rendered as the
    exact seconds-precision UTC string the Worker signed."""
    if not roots:
        return {}
    rows = db_query(
        conn,
        """SELECT batch_root, author_pubkey, worker_date, ip_hash::text AS ip_hash,
                  worker_sig, authority, timestamp_version
           FROM signing_batches WHERE batch_root = ANY(%s)""",
        [list(roots)],
    )
    return {
        r["batch_root"]: {
            "author_pubkey": r["author_pubkey"],
            "worker_date": r["worker_date"].astimezone(timezone.utc)
                                           .strftime("%Y-%m-%dT%H:%M:%SZ"),
            "ip_hash": r["ip_hash"],
            "worker_sig": r["worker_sig"],
            "authority": r["authority"],
            "timestamp_version": r["timestamp_version"],
        }
        for r in rows
    }


# The canonical grid's window (mirrors backend/embeddings.WINDOW_SECONDS) and
# the most windows a bundle may hold — 24 h of track: the importer stores
# every segment it is given, so a bundle is bounded by its track's length.
GRID_WINDOW_S = 10
MAX_GRID_WINDOWS = 24 * 3600 // GRID_WINDOW_S


def off_grid_sql(embedding: str = "e", source: str = "s") -> str:
    """The import gate's grid (sync_client._on_the_grid) as SQL over a held
    embedding and its source row: a segment at or past the declared
    duration's windows (one over the tag's whole tens), or a declared length
    under one second; no source row, or one declaring no length, holds the
    gate's whole day of windows. Such a bundle is refused by every gate, so a node neither
    seals (sign_audio) nor serves (pull_segments) one — the master's 35
    grids cut from a longer copy than their source declares were asked for
    and refused at every pull (CANON-SYNC-1 §4)."""
    windows = (f"LEAST(GREATEST(1, {source}.duration_seconds / {GRID_WINDOW_S}) + 1, "
               f"{MAX_GRID_WINDOWS})")
    return f"""(COALESCE({source}.duration_seconds <= 0, false)
             OR EXISTS (SELECT 1 FROM embedding_segments og
                         WHERE og.embedding_id = {embedding}.id
                           AND (og.segment_index < 0
                                OR og.segment_index >= COALESCE({windows}, {MAX_GRID_WINDOWS}))))"""

def pull_segments(conn, uuids: list[str], own=None) -> dict:
    """Per-track CLAP segment bundles with their seals — the signed, synced
    unit (the importer derives the mean locally; see record_sig.py). Vectors
    travel as base64 of the canonical float32-LE bytes so vector_hash verifies
    over the received bytes with no float re-derivation. The response-level
    `batches` map carries each seal's Worker timestamp so the full chain
    travels with the records and survives relay; `authors`, each author's
    certificate."""
    if not uuids:
        return {"category": "segments", "items": [], "batches": {}, "authors": {}}
    if len(uuids) > SEGMENTS_MAX_UUIDS:
        raise ValueError(
            f"segments pull is capped at {SEGMENTS_MAX_UUIDS} tracks per request")

    rows = db_query(
        conn,
        f"""SELECT e.track_id::text AS track_uuid,
                   em.id::text AS model_uuid, em.name AS model_name,
                   e.analysis_version,
                   es.segment_index, es.vector::text AS vec,
                   es.author_pubkey, es.signature, es.batch_root, es.merkle_proof,
                   {_PROVENANCE_COLS}
            FROM embeddings e
            INNER JOIN embedding_models em ON em.id = e.model_id
            INNER JOIN embedding_segments es ON es.embedding_id = e.id
            LEFT JOIN analysis_sources s ON s.id = e.analysis_source_id
            WHERE e.track_id = ANY(%s::uuid[])
              AND es.signature IS NOT NULL AND es.batch_root IS NOT NULL
              AND NOT {off_grid_sql()}
            ORDER BY e.track_id, es.segment_index""",
        [uuids],
    )

    items_by_track: dict[str, dict] = {}
    roots: set = set()
    authors: set = set()
    for r in rows:
        bundle = items_by_track.get(r["track_uuid"])
        if bundle is None:
            bundle = items_by_track[r["track_uuid"]] = {
                "track_uuid": r["track_uuid"],
                "model_uuid": r["model_uuid"],
                "model_name": r["model_name"],
                "analysis_version": r["analysis_version"],
                "provenance": _provenance_item(r),
                "segments": [],
            }
        seg = {
            "i": r["segment_index"],
            "v": base64.b64encode(
                record_sig.vector_to_bytes(_parse_vector(r["vec"]))
            ).decode("ascii"),
        }
        if r["signature"]:
            seg["author_pubkey"] = r["author_pubkey"]
            seg["signature"] = r["signature"]
            seg["batch_root"] = r["batch_root"]
            seg["proof"] = r["merkle_proof"]
            roots.add(r["batch_root"])
            authors.add(r["author_pubkey"])
        bundle["segments"].append(seg)

    return {"category": "segments", "items": list(items_by_track.values()),
            "batches": _batches_map(conn, roots),
            "authors": slice_trust.author_entries(conn, authors, own)}


def _pull_records(conn, category: str, table: str, fields: list, uuids: list[str],
                  own) -> dict:
    """A per-track record kind (audio_features, track_instruments): its
    record's fields, its methodology version and its seal, the material
    declaration the seal binds as `provenance`, a `batches` map for the
    Worker timestamps and `authors` for each author's certificate — rows
    travel sealed or not at all, and an imported row is re-served with its
    authorship intact."""
    if not uuids:
        return {"category": category, "items": [], "batches": {}, "authors": {}}
    rows = db_query(
        conn,
        f"""SELECT a.track_id::text AS track_uuid,
                   {", ".join(f"a.{c}" for c in fields)},
                   a.analysis_version,
                   a.author_pubkey, a.signature, a.batch_root, a.merkle_proof,
                   {_PROVENANCE_COLS}
            FROM {table} a
            LEFT JOIN analysis_sources s ON s.id = a.analysis_source_id
            WHERE a.track_id = ANY(%s::uuid[])
              AND a.signature IS NOT NULL AND a.batch_root IS NOT NULL""",
        [uuids],
    )
    items, roots = [], set()
    for r in rows:
        item = {k: v for k, v in r.items() if not k.startswith("p_")}
        item["provenance"] = _provenance_item(r)
        roots.add(item["batch_root"])
        items.append(item)
    return {"category": category, "items": items,
            "batches": _batches_map(conn, roots),
            "authors": slice_trust.author_entries(
                conn, {i["author_pubkey"] for i in items}, own)}


def pull_audio_features(conn, uuids: list[str], own=None) -> dict:
    """The features records (record_sig.features_payload)."""
    return _pull_records(conn, "audio_features", "audio_features",
                         record_sig.FEATURE_ORDER, uuids, own)


def pull_instruments(conn, uuids: list[str], own=None) -> dict:
    """The instruments records (record_sig.instruments_payload)."""
    return _pull_records(conn, "instruments", "track_instruments", ["instruments"],
                         uuids, own)


def pull_track_mbids(conn, track_uuids: list[str], own=None) -> dict:
    """Sealed track↔recording bindings (carry v3)."""
    return _pull_simple(
        conn, "track_mbids",
        f"""SELECT tm.track_id::text AS track_uuid,
                   tm.recording_mbid::text AS recording_mbid,
                   tm.confidence::text AS confidence, tm.matcher_version,
                   tm.created_at AS fetched_at, tm.author_pubkey,
                   tm.signature, tm.batch_root, tm.merkle_proof
            FROM track_mbids tm
            WHERE tm.track_id = ANY(%s::uuid[])
            {_SEALED_ONLY.format(t='tm')}""",
        track_uuids, own=own,
    )


# Map category name -> pull function
PULL_HANDLERS = {
    "segments": pull_segments,
    "audio-features": pull_audio_features,
    "audio_features": pull_audio_features,
    "instruments": pull_instruments,
    "track-mbids": pull_track_mbids,
    "track_mbids": pull_track_mbids,
}


# ---------------------------------------------------------------------------
# DHT-related queries
# ---------------------------------------------------------------------------

def get_enriched_artist_uuids(conn) -> list[str]:
    """
    Return artist UUIDs that have at least 1 track with embedding or audio_features.
    Used for the LAN-discovery enriched counter, NOT for DHT announcing —
    announcing scales with the node key + a rare tail (see dht_service).
    """
    rows = db_query(
        conn,
        """SELECT DISTINCT ta.artist_id::text AS artist_uuid
           FROM track_artists ta
           WHERE EXISTS (SELECT 1 FROM embeddings e WHERE e.track_id = ta.track_id)
              OR EXISTS (SELECT 1 FROM audio_features af WHERE af.track_id = ta.track_id)""",
    )
    return [r["artist_uuid"] for r in rows]


# ---------------------------------------------------------------------------
# Push-seeding (carry)
#
# Sync is pull-only, so a node that accepts no inbound connections can take
# from the network but never give: nobody can reach it to pull. Its own
# analysis of the rare tail — the part no one else has — dies with it.
# Carrying fixes the direction, not the trust: the pusher hands over rows
# that are already signed, the carrier verifies them through the ordinary
# import gate, and from then on serves them like any other row (the pull
# handlers have no owner filter, deliberately — authorship travels with the
# record).
# ---------------------------------------------------------------------------

# The tracks whose first-hand analysis this node holds sealed: what the offer
# draws from (get_pushable_tracks), and what offer_is_cut counts.
_FIRST_HAND_SEALED = """
    SELECT DISTINCT e.track_id
      FROM embeddings e
      JOIN analysis_sources s ON s.id = e.analysis_source_id
     WHERE NOT s.imported
       AND EXISTS (SELECT 1 FROM embedding_segments es
                    WHERE es.embedding_id = e.id
                      AND es.signature IS NOT NULL
                      AND es.batch_root IS NOT NULL)"""


def offer_is_cut(conn) -> bool:
    """Whether this node may have more tracks to offer than one offer takes
    — the one case where what a carrier knows and holds can change which are
    offered, and so the one case its filters are worth fetching."""
    return db_query(conn, f"SELECT count(*) > %s AS cut FROM ({_FIRST_HAND_SEALED}) m",
                    [CARRY_MAX_TRACKS])[0]["cut"]


def _carrier_wants(carrier: dict, row: dict) -> bool:
    """Whether a carrier's published filters (get_carry_filters) leave a
    candidate worth offering: the carrier knows the track by this very id
    (its `known` filter — what wanted_tracks would answer for), and lacks at
    least one thing of it this node can give (its `held` filters, one per
    carry category, as `_LACKS` reads them). A false positive in `known`
    offers a track the carrier will not name; one in `held` leaves a track
    out while that filter stands."""
    track = row["track_uuid"]
    if track not in carrier["known"]:
        return False
    held = carrier["held"]
    return (track not in held["segments"]
            or (row["gives_features"] and track not in held["audio_features"])
            or (row["gives_instruments"] and track not in held["instruments"])
            or (row["gives_binding"] and track not in held["track_mbids"]))


def get_pushable_tracks(conn, limit: int, carrier: Optional[dict] = None) -> list[dict]:
    """Tracks whose FIRST-HAND, sealed audio analysis this node can
    contribute, rarest first — {track_uuid, recordings} rows; the offer
    round speaks the recordings (v4).

    The gate is the track's own, every condition load-bearing:
      * sealed segments — unsigned material must not travel at all;
      * first-hand source (analysis_sources NOT imported) — re-pushing what
        we pulled from someone else spreads nothing new and burns a
        carrier's budget;
      * a recording to name the track by — the offer round speaks MBIDs.
        Two sources, one per identity path: the canon matcher's sealed
        track_mbids binding (owned files), or a tracklist slot's
        recording_mbid (a phantom minted from MusicBrainz's tracklist — its
        slot IS the binding; a phantom never went through the matcher);
      * a trustworthy identity: either the primary artist has a non-phantom
        MB anchor (a phantom anchor is a Last.fm-name guess, an unsplit
        "A feat. B" mess has none), or the recording came off the MB-minted
        tracklist of an RG-anchored album — MB's own recording under MB's
        own release-group needs no artist guess to vouch for it, and the
        stream enricher already refused audio whose length disagreed with
        MB's.

    No album condition (CARRY-BY-ID-1, 2026-12-08): what keeps an analysis
    on its audio is the carrier's double key — its own track uuid for the
    recording offered, the pusher serving only uuids it holds —, never a
    tracklist row; an id the carrier lacks is never asked for. Until then a
    sealed tracklist row under a sealed RG-anchored album was required too,
    and held back 5 530 of the master's first-hand tracks (1 671 of them
    passing every condition above).

    Rarest first (Last.fm listeners of the primary artist, unknown counts
    rarest) for the same reason the DHT tail is: anything popular reaches
    the network anyway.

    `carrier`: the filters the carrier publishes (get_carry_filters, read
    by read_carry_filters). Since 2026-12-08 (CARRY-OFFER-1) a candidate it
    would not answer for, or holds everything of that this node can give,
    is left out before the cut (_carrier_wants), so the offer reaches past
    both, rarest first. Until then the cut came first: a carrier holding or
    not knowing those `limit` answered nothing, every round, and the rest of
    the list was never offered to anyone. The rows come sorted from the
    query and are only tested here — a Bloom filter is no SQL predicate."""
    if limit <= 0:
        return []
    sql = f"""WITH mine AS ({_FIRST_HAND_SEALED}),
           slots AS (
               SELECT m.track_id,
                      coalesce(bool_or(at2.recording_mbid IS NOT NULL
                                       AND al.musicbrainz_id IS NOT NULL), false) AS mb_native,
                      array_remove(array_agg(DISTINCT at2.recording_mbid::text),
                                   NULL) AS slot_recordings
                 FROM mine m
                 LEFT JOIN album_tracks at2 ON at2.track_id = m.track_id
                 LEFT JOIN albums al        ON al.id = at2.album_id
                GROUP BY m.track_id
           )
           SELECT t.id::text AS track_uuid,
                  (SELECT array_agg(DISTINCT r)
                     FROM (SELECT tm.recording_mbid::text AS r
                             FROM track_mbids tm
                            WHERE tm.track_id = t.id
                              AND tm.signature IS NOT NULL
                            UNION ALL
                           SELECT unnest(sn.slot_recordings)) u) AS recordings,
                  -- what the pull handlers would serve of it beside its segments
                  EXISTS (SELECT 1 FROM audio_features a
                           WHERE a.track_id = t.id{_SEALED_ONLY.format(t="a")}) AS gives_features,
                  EXISTS (SELECT 1 FROM track_instruments a
                           WHERE a.track_id = t.id{_SEALED_ONLY.format(t="a")}) AS gives_instruments,
                  EXISTS (SELECT 1 FROM track_mbids a
                           WHERE a.track_id = t.id{_SEALED_ONLY.format(t="a")}) AS gives_binding
             FROM slots sn
             JOIN tracks t         ON t.id = sn.track_id
             JOIN track_artists ta ON ta.track_id = t.id AND ta.role = 'primary'
             LEFT JOIN artist_bios ab ON ab.artist_id = ta.artist_id
            WHERE (sn.mb_native
                   OR EXISTS (SELECT 1 FROM artist_mbids am
                               WHERE am.artist_id = ta.artist_id
                                 AND am.confidence <> 'phantom'))
              AND (cardinality(sn.slot_recordings) > 0
                   OR EXISTS (SELECT 1 FROM track_mbids tm
                               WHERE tm.track_id = t.id
                                 AND tm.signature IS NOT NULL))
            GROUP BY t.id, sn.slot_recordings
            ORDER BY MAX(ab.listeners) ASC NULLS FIRST, t.id"""
    if carrier is None:
        return [dict(r) for r in db_query(conn, sql + " LIMIT %s", [limit])]
    offer = []
    # A holdable server-side cursor, as the holdings filter streams: the
    # rows are read in order until the offer is full, never all at once.
    with conn.cursor(name="sautium_carry_offer", withhold=True,
                     cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.itersize = 2000
        cur.execute(sql)
        for row in cur:
            if _carrier_wants(carrier, row):
                offer.append(dict(row))
                if len(offer) == limit:
                    break
    return offer


# The tables of per-track analysis records, each row linked to its source.
_ANALYSIS_TABLES = ("embeddings", "audio_features", "track_instruments")

def _analysis_of(imported: bool) -> str:
    """A track holds analysis of any kind under an imported source, or
    under one of this node's own; the track's uuid expression as {t}."""
    return "(" + " OR ".join(
        f"""EXISTS (SELECT 1 FROM {table} c_x
                      JOIN analysis_sources c_s ON c_s.id = c_x.analysis_source_id
                     WHERE c_x.track_id = {{t}} AND {"" if imported else "NOT "}c_s.imported)"""
        for table in _ANALYSIS_TABLES) + ")"


# A track this node CARRIES: it holds another author's analysis of it, of any
# kind — a phantom it streamed itself and was pushed the features or the
# instruments of included. What follows for it adds nothing to carry.
_CARRIED = _analysis_of(imported=True)
# Of those, the ones that spend the carry room: no analysis of this node's
# own. A phantom it streamed itself takes others' features or instruments
# without spending it (an instruments map is a kilobyte of a unit budgeted at
# ~46 KB) — as many as the owner streamed.
_OWN_ANALYSIS = _analysis_of(imported=False)


def count_carried_tracks(conn) -> int:
    """How many tracks this node holds another author's analysis for, of any
    kind, while owning no file and holding no analysis of its own — the
    honest meter for "disk spent on someone else's behalf". Analysis of
    tracks we DO own is not carrying, it is our own library, however it
    arrived; nor is what joins a phantom's own analysis."""
    rows = db_query(
        conn,
        "SELECT count(DISTINCT x.track_id) AS n FROM ("
        + " UNION ALL ".join(f"""SELECT r.track_id FROM {table} r
                                   JOIN analysis_sources s ON s.id = r.analysis_source_id
                                  WHERE s.imported""" for table in _ANALYSIS_TABLES)
        + f""") x WHERE NOT EXISTS (SELECT 1 FROM owned_files f WHERE f.track_id = x.track_id)
                 AND NOT {_OWN_ANALYSIS.format(t="x.track_id")}""",
    )
    return int(rows[0]["n"]) if rows else 0


def _is_uuid(value) -> bool:
    """A uuid as the database writes it, lower-case and hyphenated — not
    urn:, braces or bare hex, which UUID() takes and ::uuid does not, nor
    another spelling of one that would miss it in a lookup."""
    try:
        return str(UUID(value)) == value
    except (TypeError, ValueError, AttributeError):
        return False


def phantom_layer_on(conn) -> bool:
    """The owner's switch over the phantom layer (discovery.phantom_layer):
    on unless explicitly off — a missing row is the default
    (backend/routers/settings._DEFAULTS)."""
    with conn.cursor() as cur:
        cur.execute("SELECT value FROM user_settings WHERE key = 'discovery.phantom_layer'")
        row = cur.fetchone()
    return not (row is not None and row[0] is False)


# What a track lacks, per carry category — the test both the offer's answer
# and a push's admission make: no held record of it (HOLDS_*).
_LACKS = {
    "segments": "NOT " + HOLDS_SEGMENTS,
    "audio_features": "NOT " + HOLDS_FEATURES,
    "instruments": "NOT " + HOLDS_INSTRUMENTS,
    # any binding is held, of whatever matcher: as for the analysis records
    # (HELD_RECORD), the planner asks for nothing the importer would drop —
    # a peer's older binding pushed again would be — and a newer one replaces
    # an older imported one when a pull brings it (_import_track_mbids)
    "track_mbids": "NOT EXISTS (SELECT 1 FROM track_mbids tm WHERE tm.track_id = {t})",
}


def wanted_for_push(conn, category: str, items: list, budget: int) -> list:
    """Of the items a peer PUSHED, the ones this node takes — what its own
    answer to an offer (wanted_tracks) would have named: a track this node
    knows by a recording MBID, a tracklist slot's or its own binding's — for
    a binding, that very recording, which only a slot's can name (a track
    with a binding of its own lacks none) —,
    lacking the category, owned or, with the phantom layer on, phantom: one
    carried here already (_CARRIED: another author's analysis of it, of any
    kind, is here — what follows adds nothing to carry) or holding analysis
    of this node's own (_OWN_ANALYSIS: what joins it spends no room), or one
    more within the room the carry limit leaves (an owned track's gap-fill is
    never carrying either: count_carried_tracks counts neither).
    One item per track (per track and recording for a binding), but for a
    record category, whose every item of a track taken goes to the importer
    to choose from. No offer state is kept: the
    push is judged by the same rules as the offer. The room is read per
    push, and pushes in flight at once may each spend it: the limit is
    exceeded by at most what they carry together, a part each (900 KiB) —
    a soft ceiling, where serialising them would hold every thread that
    serves peers behind one import."""
    binding = category == "track_mbids"
    # A record category keeps every item of a track it takes: which one lands
    # is the importer's choice — its newest methodology among those whose
    # seal verifies, as for a pull of the same payload.
    records = category in ("audio_features", "instruments")
    keyed: dict = {}
    for it in items:
        key = (it.get("track_uuid"), it.get("recording_mbid") if binding else None)
        if _is_uuid(key[0]) and (not binding or _is_uuid(key[1])):
            keyed.setdefault(key, []).append(it)
    if not keyed or budget <= 0:
        return []
    room = budget - count_carried_tracks(conn)
    rows = db_query(conn, f"""
        WITH cand AS (
            SELECT p.id, p.rec,
                   EXISTS (SELECT 1 FROM owned_files f WHERE f.track_id = p.id) AS owned,
                   {_CARRIED.format(t="p.id")} AS carried,
                   {_OWN_ANALYSIS.format(t="p.id")} AS own_analysis
              FROM unnest(%(ids)s::uuid[], %(recs)s::uuid[]) AS p(id, rec)
             WHERE (EXISTS (SELECT 1 FROM album_tracks at2
                             WHERE at2.track_id = p.id AND at2.recording_mbid IS NOT NULL
                               AND (p.rec IS NULL OR at2.recording_mbid = p.rec))
                    OR EXISTS (SELECT 1 FROM track_mbids tm
                                WHERE tm.track_id = p.id
                                  AND (p.rec IS NULL OR tm.recording_mbid = p.rec)))
               AND {_LACKS[category].format(t="p.id")})
        SELECT id::text AS track_uuid, rec::text AS rec FROM cand
         WHERE owned OR ((carried OR own_analysis) AND %(phantoms)s)
        UNION ALL
        (SELECT id::text, rec::text FROM cand
          WHERE NOT owned AND NOT carried AND NOT own_analysis AND %(phantoms)s
          ORDER BY id LIMIT %(room)s)""",
        {"ids": [k[0] for k in keyed], "recs": [k[1] for k in keyed],
         "phantoms": phantom_layer_on(conn), "room": max(room, 0)})
    return [it for r in rows
            for it in keyed[(r["track_uuid"], r["rec"])][:None if records else 1]]


# The tracks an offered recording names here: a tracklist slot (MusicBrainz's
# places) or the track's own binding (track_mbids — an owned file's, which has
# no slot where its album holds none). `recording` is the condition on the
# recording column, {r}. What wanted_tracks matches, and what the carry's
# `known` filter is drawn from: one fragment, so the two cannot part.
def _recorded_tracks(recording: str) -> str:
    return f"""SELECT at2.track_id FROM album_tracks at2
                WHERE at2.recording_mbid IS NOT NULL
                  AND {recording.format(r="at2.recording_mbid")}
               UNION
               SELECT tm.track_id FROM track_mbids tm
                WHERE {recording.format(r="tm.recording_mbid")}"""


# A matched track's standing, over a relation `c` of track_id: owned, carried
# here already, or holding analysis of this node's own.
def _standing(t: str) -> str:
    return (f"EXISTS (SELECT 1 FROM owned_files f WHERE f.track_id = {t}) AS owned, "
            f"{_CARRIED.format(t=t)} AS carried, {_OWN_ANALYSIS.format(t=t)} AS own_analysis")


# Of the matched tracks, the ones an answer names whatever the room (%(p)s:
# the phantom layer is on) — the room is for the rest of the phantoms.
_TAKEN = "owned OR ((carried OR own_analysis) AND %(p)s)"
_ROOMED = "NOT owned AND NOT carried AND NOT own_analysis AND %(p)s"


def wanted_tracks(conn, recording_mbids: list[str], budget: int) -> dict:
    """Answer an offer (v4): the offer speaks recording MBIDs, the answer
    speaks OUR track uuids — and only uuids that already exist here.

    The existence rule is the whole taste filter: this node's phantom
    catalogue grew from its own discovery graph, so a recording it has no
    row for is a recording it never cared about, and nothing gets minted
    to hold it (_recorded_tracks).

    The uuid answer is the integrity gate: the pusher can only
    serve uuids it also holds, which is exactly the set where the author's
    track-uuid-bound seals survive re-serve. Same-name-different-recording
    dies in the MBID join; same-recording-different-name dies because the
    pusher holds no such uuid. Owned tracks with analysis gaps match too —
    that is ordinary gap-fill through the same door.

    Structural categories are never asked for (the skeleton is already
    here, MB-canonical); track_mbids ARE — a phantom's recording lives in
    album_tracks, not track_mbids, and the sealed marks are cheap.

    What it can answer for, and what it holds per category, it publishes
    as the carry filters (get_carry_filters), drawn from the same fragments."""
    empty = {c: [] for c in CARRY_CATEGORIES}
    if not recording_mbids or budget <= 0:
        return empty
    room = budget - count_carried_tracks(conn)

    mbids = recording_mbids[:CARRY_MAX_TRACKS]
    # The phantom layer is the owner's switch: off, only owned tracks are
    # wanted — their gap-fill is the node's own library. As a push is judged
    # (wanted_for_push): a phantom carried here already, or holding analysis
    # of this node's own, is wanted whatever the room — what it lacks adds
    # nothing to carry —, and the room is for the other phantoms.
    matched = db_query(
        conn,
        f"""WITH m AS ({_recorded_tracks("{r} = ANY(%(m)s::uuid[])")}),
                c AS (SELECT m.track_id, {_standing("m.track_id")} FROM m)
           SELECT track_id::text AS track_uuid FROM c WHERE {_TAKEN}
           UNION ALL
           (SELECT track_id::text FROM c WHERE {_ROOMED}
             ORDER BY track_id LIMIT %(room)s)""",
        {"m": mbids, "p": phantom_layer_on(conn), "room": max(room, 0)},
    )
    uuids = [r["track_uuid"] for r in matched]
    if not uuids:
        return empty

    out = dict(empty)
    for category in CARRY_CATEGORIES:
        out[category] = [r["track_uuid"] for r in db_query(
            conn,
            f"""SELECT u.id::text AS track_uuid
                  FROM unnest(%s::uuid[]) AS u(id)
                 WHERE {_LACKS[category].format(t="u.id")}""",
            [uuids])]
    return out


# The carry filters (CARRY-OFFER-1, 2026-12-08): what a carrier publishes so a
# pusher can leave out, before it cuts its rarest, what the answer would never
# name — Bloom filters over this node's own track ids:
#   * `known` — the tracks an offer can reach (_recorded_tracks) that an answer
#     would name (_TAKEN, and _ROOMED while the carry room is not spent);
#   * `held` — per carry category, the tracks that do not lack it (_LACKS).
# Two parts, each with its own version, so a pusher fetches the large `known`
# part again only when it moved. Built on a request, when the part's version
# moved — read at most every _HOLDINGS_RECHECK_S, as the holdings filter's.
CARRY_FILTERS_FPR = HOLDINGS_FPR
# A carry category's held filter is drawn from the table holding its records.
_HELD_FROM = {"segments": "embeddings", "audio_features": "audio_features",
              "instruments": "track_instruments", "track_mbids": "track_mbids"}
# What a known filter of a spent room or of an owner's phantom layer off can
# hold: an owned track, or one with analysis of any source (_CARRIED or
# _OWN_ANALYSIS) — the narrowing that keeps _TAKEN off every slot's track.
_MAY_BE_TAKEN = """(SELECT track_id FROM owned_files
                    UNION SELECT track_id FROM embeddings
                    UNION SELECT track_id FROM audio_features
                    UNION SELECT track_id FROM track_instruments)"""

_carry_filters_lock = threading.Lock()
_carry_filters: dict = {part: {"checked_at": 0.0, "version": None, "payload": None}
                        for part in ("known", "held")}


def _writes(conn, tables: tuple) -> int:
    """Rows ever written to `tables`, from the statistics collector: moves on
    every insert, update and delete — a re-keyed slot's too, which changes no
    count."""
    return int(db_query(conn, """SELECT coalesce(sum(n_tup_ins + n_tup_upd + n_tup_del), 0) AS n
                                   FROM pg_stat_user_tables WHERE relname = ANY(%s)""",
                        [list(tables)])[0]["n"])


def _known_part(conn, budget: int) -> tuple[str, Callable[[], dict]]:
    """(version, build) of the known part. Its tracks are every track an
    offer reaches while the phantom layer is on and the room not spent
    (_TAKEN or _ROOMED holds for each), else those _TAKEN names; none when
    this node carries nothing (budget 0: wanted_tracks answers nothing)."""
    if budget <= 0:
        return "none", lambda: {"tracks": _filter_of(conn, "SELECT NULL::text WHERE FALSE")}
    phantoms = phantom_layer_on(conn)
    open_room = phantoms and budget - count_carried_tracks(conn) > 0
    counts = db_query(conn, """SELECT (SELECT count(*) FROM album_tracks
                                        WHERE recording_mbid IS NOT NULL) AS slots,
                                      (SELECT count(*) FROM track_mbids) AS bindings""")[0]
    tables = ("album_tracks", "track_mbids") + (() if open_room else (
        "media_files", "hqp_library_files", "embeddings", "audio_features",
        "track_instruments", "analysis_sources"))
    version = (f"{int(phantoms)}{int(open_room)}.{counts['slots']}.{counts['bindings']}"
               f".{_writes(conn, tables)}")
    reached = _recorded_tracks("TRUE")
    if open_room:
        sql, params = f"SELECT r.track_id::text FROM ({reached}) r", None
    else:
        sql, params = f"""
            WITH c AS (SELECT r.track_id, {_standing("r.track_id")}
                         FROM ({reached}) r
                        WHERE r.track_id IN {_MAY_BE_TAKEN})
            SELECT track_id::text FROM c WHERE {_TAKEN}""", {"p": phantoms}
    return version, lambda: {"tracks": _filter_of(conn, sql, params)}


def _held_part(conn) -> tuple[str, Callable[[], dict]]:
    """(version, build) of the held part: per carry category, the tracks
    that do not lack it — `_LACKS`, the test the answer makes."""
    tables = tuple(_HELD_FROM.values())
    counts = db_query(conn, "SELECT " + ", ".join(
        f"(SELECT count(*) FROM {t}) AS {t}" for t in tables))[0]
    version = (".".join(str(counts[t]) for t in tables) + "."
               + str(_writes(conn, tables + ("embedding_segments", "analysis_sources",
                                             "media_files"))))
    return version, lambda: {c: _filter_of(conn, f"""
        SELECT DISTINCT x.track_id::text FROM {_HELD_FROM[c]} x
         WHERE NOT ({_LACKS[c].format(t="x.track_id")})""") for c in CARRY_CATEGORIES}


def _filter_of(conn, sql: str, params=None) -> BloomFilter:
    capacity = db_query(conn, f"SELECT count(*) AS n FROM ({sql}) u", params)[0]["n"]
    bf = BloomFilter.sized(max(int(capacity), 1000), CARRY_FILTERS_FPR)
    with conn.cursor(name="sautium_carry_filter", withhold=True) as cur:
        cur.itersize = 50_000
        cur.execute(sql, params)
        bf.update(uid for (uid,) in cur)
    return bf


def get_carry_filters(conn, budget: int, known: Optional[str] = None,
                      held: Optional[str] = None) -> dict:
    """The carry filters: {"known": {"version", "tracks": filter},
    "held": {"version", <category>: filter, ...}}. `known` / `held` are the
    versions the caller already holds — an unchanged part answers
    {"version", "unchanged": true}. `budget` is this node's carry limit."""
    have = {"known": known, "held": held}
    out = {}
    with _carry_filters_lock:
        now = time.monotonic()
        for part in ("known", "held"):
            state = _carry_filters[part]
            if state["payload"] is None or now - state["checked_at"] > _HOLDINGS_RECHECK_S:
                version, build = (_known_part(conn, budget) if part == "known"
                                  else _held_part(conn))
                if version != state["version"]:
                    t0 = time.monotonic()
                    filters = build()
                    state.update(version=version, payload={
                        "version": version, **{k: f.to_dict() for k, f in filters.items()}})
                    logger.info(f"Carry filter '{part}' rebuilt: "
                                f"{sum(f.n for f in filters.values())} entries, "
                                f"{sum(len(f.bits) for f in filters.values()) // 1024} KB, "
                                f"{time.monotonic() - t0:.1f}s")
                state["checked_at"] = now
            out[part] = ({"version": state["version"], "unchanged": True}
                         if have[part] and have[part] == state["version"] else state["payload"])
    return out


def read_carry_filters(answer: dict, cached: Optional[dict]) -> dict:
    """A carrier's get_carry_filters answer as the pusher keeps it:
    {"known": {"version", "filter"}, "held": {"version", "filters"}}, an
    unchanged part taken from `cached`. ValueError for a part that does not
    read, or an "unchanged" part the pusher does not hold."""
    out = {}
    for part in ("known", "held"):
        got = answer.get(part) if isinstance(answer, dict) else None
        if not isinstance(got, dict) or not isinstance(got.get("version"), str):
            raise ValueError(f"no {part} part")
        if got.get("unchanged") is True:
            if cached is None or cached[part]["version"] != got["version"]:
                raise ValueError(f"an unchanged {part} part not held")
            out[part] = cached[part]
        elif part == "known":
            out[part] = {"version": got["version"], "filter": BloomFilter.from_dict(got.get("tracks"))}
        else:
            out[part] = {"version": got["version"],
                         "filters": {c: BloomFilter.from_dict(got.get(c)) for c in CARRY_CATEGORIES}}
    return out


ANNOUNCE_TAIL_SQL = f"""
    WITH analyzed AS (
        SELECT e.track_id FROM embeddings e
          LEFT JOIN analysis_sources s ON s.id = e.analysis_source_id
         WHERE {HELD_EMBEDDING}
        UNION
        SELECT a.track_id FROM audio_features a
          LEFT JOIN analysis_sources s ON s.id = a.analysis_source_id
         WHERE {HELD_RECORD}
    )
    SELECT ta.artist_id::text AS artist_uuid
      FROM analyzed x
      JOIN track_artists ta ON ta.track_id = x.track_id
      LEFT JOIN artist_bios ab ON ab.artist_id = ta.artist_id
     WHERE NOT EXISTS (
         SELECT 1 FROM seed_picks sp
         JOIN album_tracks at2 ON at2.album_id = sp.album_id
        WHERE at2.track_id = x.track_id
     )
       AND NOT EXISTS (
         SELECT 1 FROM owned_files f
         JOIN album_variants av ON av.id = f.album_variant_id
         JOIN seed_picks sp ON sp.album_id = av.album_id
        WHERE f.track_id = x.track_id
     )
     GROUP BY ta.artist_id
     ORDER BY MAX(ab.listeners) ASC NULLS FIRST
     LIMIT %s
"""


def get_announce_tail_uuids(conn, limit: int) -> list[str]:
    """The rare-artist tail to announce by exact key (see dht_service).

    One test: does this node HOLD analysis for the artist's tracks.
    Analysis is what a peer can actually pull, so the announce mirrors
    serveability, not file ownership — the announce used to require
    media_files, which silently dropped everything servable-but-fileless:
    carried rows (whose author suppresses its own announces, making the
    carrier their only DHT address), stream-derived analysis, and
    first-hand analysis orphaned by a prune (file deleted, embeddings
    deliberately kept). Meanwhile an owned-but-unanalyzed file advertises
    nothing a peer wants. "Has analysis" covers all of it exactly.

    The MB-minted phantom tracklist layer never enters: millions of
    track_artists rows, none with an embeddings row — which is also why
    the query drives FROM the analyzed set (tens of thousands) instead of
    filtering track_artists.

    Seed-pick tracks are excluded on every node, the master included:
    their analysis ships in every install's seed bundle, and universally
    held is the same as popular — an exact DHT key spent on it is wasted
    and, on a fresh node, would make the tail 100% identical seeds. An
    artist with any non-seed analyzed track still enters via those
    tracks.

    Ranked by Last.fm listeners as the rarity proxy: a peer's random node
    sample will surface anything popular anyway, so an exact key is only
    worth spending on artists nobody else is likely to have. NULL listeners
    (unknown to Last.fm) rank rarest.
    """
    if limit <= 0:
        return []
    return [r["artist_uuid"] for r in db_query(conn, ANNOUNCE_TAIL_SQL, [limit])]


def get_track_uuids_for_artist(conn, artist_uuid: str) -> list[str]:
    """Return track UUIDs linked to a specific artist."""
    rows = db_query(
        conn,
        "SELECT track_id::text FROM track_artists WHERE artist_id = %s::uuid",
        [artist_uuid],
    )
    return [r["track_id"] for r in rows]


# A track's audio analysis, as the gap sets count it: what this node holds
# (HOLDS_SEGMENTS, HOLDS_FEATURES, HOLDS_INSTRUMENTS). A mean without sealed
# segments — what the unsealed mean pull once left behind, or an imported grid
# a shed unsealed — is a gap: sealed segments replace it at the next pull.
_ANALYSED = HOLDS_SEGMENTS.format(t="ta.track_id")
_FEATURED = HOLDS_FEATURES.format(t="ta.track_id")
_INSTRUMENTED = HOLDS_INSTRUMENTS.format(t="ta.track_id")
# A track an owned file (here or at the HQPlayer) or a completed, unskipped
# listen engages — split_engaged's rule, per track.
_ENGAGED_TRACK = """(EXISTS (SELECT 1 FROM owned_files f WHERE f.track_id = {t})
                    OR EXISTS (SELECT 1 FROM listening_history lh
                                WHERE lh.track_id = {t} AND lh.completed AND NOT lh.skipped))"""


RARE_SEARCH_SQL = f"""
    WITH engaged AS (
        SELECT DISTINCT ta.artist_id
          FROM track_artists ta
         WHERE EXISTS (SELECT 1 FROM owned_files f
                        WHERE f.track_id = ta.track_id)
            OR EXISTS (SELECT 1 FROM listening_history lh
                        WHERE lh.track_id = ta.track_id
                          AND lh.completed AND NOT lh.skipped)
    )
    SELECT ta.artist_id::text AS artist_uuid
      FROM engaged e
      JOIN track_artists ta ON ta.artist_id = e.artist_id
      LEFT JOIN artist_bios ab ON ab.artist_id = ta.artist_id
     WHERE NOT {_ANALYSED}
       AND NOT {_FEATURED}
     GROUP BY ta.artist_id
     ORDER BY MAX(ab.listeners) ASC NULLS FIRST, ta.artist_id
"""


def get_rare_search_uuids(conn) -> list[str]:
    """The artists worth an exact DHT key: ENGAGED (an owned file or a
    completed, unskipped listen — the same gate as split_engaged and the
    similars pull) with a track this node holds no analysis for, rarest
    first (the announce tail's order — the popular ones are found through
    the node key, the rare ones are what a per-artist key is for).

    Engagement is the whole point. The audio gap set alone is, on a node
    with the phantom layer, the phantom layer: thousands of artists nobody
    owns, nobody has listened to and — since a tail announces only HELD
    analysis — nobody announces. Asking the DHT for those was 47 s of dead
    traversals per run for an answer of zero, every run."""
    return [r["artist_uuid"] for r in db_query(conn, RARE_SEARCH_SQL)]


def get_incomplete_artist_uuids(conn) -> list[str]:
    """
    Artist UUIDs with at least one track missing analysis in ANY category —
    segments, features, instruments — the trigger set for a sync run, and
    what every peer of it is asked about (since 2026-11-10 the internet
    tier's drain and the master hint too, not only the manual and LAN
    peers): partial states as well — embeddings landed but features didn't
    (a transient pull failure, an imported track whose features the records'
    cutover deleted), or an author's instrument pass came days after its
    sonic one. Only the DHT's exact keys keep to a track holding neither
    (get_rare_search_uuids): a partial gap costs no DHT traffic. Inventory +
    _compute_needed at the peer/category level filter out anything we
    already have, the peers' instruments filters keep an instruments gap no
    peer can fill a local test, and the walk reads this set only for a peer
    that may hold something new — once a run, and again only after a peer
    imported (sync_walk, BACKGROUND-COST-1): it costs ~10 s and ~0.3 GB of
    temp files on a node with the phantom layer.

    Until 2026-09-19 a missing bio, tag list, similars or track stats was a
    trigger too; that layer is node-local now (Last.fm's API terms) and no
    peer can fill it.
    """
    rows = db_query(
        conn,
        f"""SELECT DISTINCT ta.artist_id::text AS artist_uuid
           FROM track_artists ta
           WHERE NOT {_ANALYSED} OR NOT {_FEATURED} OR NOT {_INSTRUMENTED}""",
    )
    return [r["artist_uuid"] for r in rows]


# The instant a gap set is read at, as the changed-since test reads it: a
# track's updated_at is the start of the transaction that wrote it last (its
# insert, or the canon's re-key of its id, a rename), so a row a transaction
# older than the read had not committed yet carries an earlier time than the
# read's now() — the oldest open transaction's start (equal to that
# transaction's now(), hence the test's >=) is the instant before which every
# row the read could not see was begun. Read with the node's own role, which
# sees its own sessions' xact_start; a long transaction (a dump, an idle one)
# only widens the next ask.
GAPS_AT_SQL = """
    SELECT least(now(), (SELECT min(xact_start) FROM pg_stat_activity
                          WHERE datname = current_database() AND xact_start IS NOT NULL
                            AND backend_type = 'client backend')) AS at"""


def gaps_at(conn):
    return db_query(conn, GAPS_AT_SQL)[0]["at"]


def get_incomplete_since(conn, since, phantoms: bool) -> list[dict]:
    """The tracks written here at or after `since` (gaps_at's instant: a mint,
    the canon's re-key of an id, any change of the row) that miss analysis in
    any category, as (track, core) rows — core_and_bulk's split read off those
    tracks alone: a track of an engaged artist is the core (with the phantom
    layer off, only one an owned file or a completed listen engages itself),
    the rest the bulk. What a peer that had nothing new for us at `since`, and
    still holds the same, was never asked about (sync_walk's note,
    BACKGROUND-COST-1 R2)."""
    return db_query(
        conn,
        f"""WITH gap AS MATERIALIZED (
                SELECT DISTINCT ta.track_id, ta.artist_id
                  FROM tracks t
                  JOIN track_artists ta ON ta.track_id = t.id
                 WHERE t.updated_at >= %(since)s
                   AND (NOT {_ANALYSED} OR NOT {_FEATURED} OR NOT {_INSTRUMENTED})),
            engaged AS (                                -- once an artist, not once a track
                SELECT d.artist_id FROM (SELECT DISTINCT artist_id FROM gap) d
                 WHERE EXISTS (SELECT 1 FROM track_artists x
                                WHERE x.artist_id = d.artist_id
                                  AND {_ENGAGED_TRACK.format(t="x.track_id")}))
            SELECT g.track_id::text AS track,
                   bool_or(e.artist_id IS NOT NULL
                           AND (%(phantoms)s OR {_ENGAGED_TRACK.format(t="g.track_id")})) AS core
              FROM gap g
              LEFT JOIN engaged e ON e.artist_id = g.artist_id
             GROUP BY g.track_id""",
        {"since": since, "phantoms": phantoms},
    )
