"""
Shared sync SQL queries for Sautium.

Framework-agnostic module: takes a psycopg2 connection, returns dicts.
Used by both the aiohttp P2P sync server and the FastAPI backend.
"""

import base64
import hashlib
import logging
import re
import threading
import time
from datetime import datetime, timezone
from functools import partial
from typing import Optional
from uuid import UUID

import psycopg2.extras

from desktop.p2p import record_sig, slice_trust, terms, wire
from desktop.p2p.bloom import BloomFilter

logger = logging.getLogger(__name__)

# Sync-protocol capabilities advertised on /health. Peers pick pull categories
# by this list: "segments" = this node serves per-track segment bundles
# (pull category `segments`, seals on the wire) — the one way audio
# analysis travels: the unsealed mean-vector pull is gone (2026-11-03), so a
# peer without the capability is asked for no audio at all. Mirrored by the
# FastAPI backend (backend/routers/sync.py SYNC_CAPABILITIES) — keep in step.
# `features-<N>` names the newest features method this node takes (its import
# gate refuses a later one, sync_client._NEWEST_ANALYSIS): a pusher sends no
# later one (features_taken; since 2026-12-23, KEY-TEMPO-2).
_FEATURES_TAKEN = "features-"
FEATURES_CAPABILITY = f"{_FEATURES_TAKEN}{record_sig.FEATURES_ANALYSIS_VERSION}"
CAPABILITIES = ["segments", "carry", "holdings", "carry-filters", "lyrics-vectors", FEATURES_CAPABILITY]


def features_taken(capabilities) -> int:
    """The newest features method a carrier of these /health capabilities
    takes: the one its `features-<N>` names, 2 where it names none (every
    release before the capability computes 2). What the offer counts as given
    and what the push sends both read this, so a carrier a release behind is
    neither offered a track for features it would refuse nor sent them."""
    named = (re.fullmatch(_FEATURES_TAKEN + r"([0-9]{1,4})", c) for c in capabilities)
    return max((int(m[1]) for m in named if m), default=2)


# Tracks one pull names, any category: what every release's client asks for
# at most (it asks 500, and 100 of segments). A record is 10 KB at the most
# and one a track, so the count bounds the answer — but the segments', whose
# bundles hold a segment for each ten seconds of a track, and the bindings',
# of which a track may have any number.
PULL_MAX_UUIDS = 500
# A segments answer, in bytes of its JSON (pull_segments): under the 64 MiB
# a client reads of one (api_client._PEER_BOUNDS). A page of 100 songs is
# 15 MB, a track of a whole day 38; a bundle over it by itself is left out.
PULL_ANSWER_MAX_BYTES = 48 * 1024 * 1024
# Bindings in one answer (pull_track_mbids): ten a track asked about, where a
# track has one or two.
PULL_MAX_BINDINGS = 10 * PULL_MAX_UUIDS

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


# ---------------------------------------------------------------------------
# Inventory
# ---------------------------------------------------------------------------

EMPTY_INVENTORY = {"tracks": [], "embeddings": [], "audio_features": [], "instruments": [],
                   "lyrics": []}


# Rows the sync protocol will hand out: sealed ones. The inventory and the
# holdings filter must draw from the same population, or a filter hit would
# be a promise the inventory then breaks.
_SIGNED = "signature IS NOT NULL AND batch_root IS NOT NULL"


def served_model(embedding: str = "e") -> str:
    """The predicate that an embedding row `embedding` (its alias) is of the
    one model a segment is of (record_sig.SEGMENT_MODEL_UUID): the grid this
    node serves of a track, one at most (embeddings is UNIQUE(track_id,
    model_id)) — the pull, the inventory's row, the carry's offer and what
    a node holds (HELD_EMBEDDING) read it. A grid of another model (a
    peer's, taken before the gate refused them) is served nowhere and held
    by nobody, a gap the served grid fills and replaces: until 2026-12-21 a track's sealed
    segments of every model went out as one bundle under the first one's
    fields, which every asker's gate dropped, at every sync (SYNC-SEAL-2,
    B-467)."""
    return f"{embedding}.model_id = '{record_sig.SEGMENT_MODEL_UUID}'::uuid"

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
# A track held only at an HQPlayer's library has no file a pass reads. A grid
# is held only of the served model (served_model; since 2026-12-21,
# SYNC-SEAL-2): what the holdings and the announce say a node holds is of the
# model its inventory serves, and a track whose grid is of another model alone
# is a gap — its served grid, once it lands, replaces an imported one of
# another model (sync_client._write_bundle). Row-level, over embeddings `e` and
# a record table `a` (audio_features, track_instruments), each LEFT JOINed to analysis_sources `s`. A
# grid's segments are read as their bundle's counts (embedding_seals, kept by triggers on
# embedding_segments), never segment by segment: the vectors are the database's largest heap.
HELD_EMBEDDING = f"""({served_model("e")} AND ((s.id IS NOT NULL AND NOT s.imported)
     OR EXISTS (SELECT 1 FROM embedding_seals z
                 WHERE z.embedding_id = e.id AND z.segments > 0
                   AND (z.unsigned = 0
                        OR (s.id IS NULL
                            AND EXISTS (SELECT 1 FROM media_files f
                                         WHERE f.track_id = e.track_id AND f.is_analysis_source))))))"""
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

# The kinds of record the owner may withhold for a track (withheld_records,
# TERMS-1): every serve path of a kind leaves a withheld track out — the
# pulls, and so the carry's push, the seed and the share file, which read
# them; the inventory; the holdings filter; the carry's offer. A withheld
# record is still HELD: the planner asks for none, and nothing is deleted.
WITHHELD_KINDS = ("lyrics_vector", "segments", "audio_features", "instruments")


def not_withheld(kind: str, t: str) -> str:
    """The predicate that the track `t` (its uuid expression) is not
    withheld for `kind`, one of WITHHELD_KINDS."""
    assert kind in WITHHELD_KINDS
    return (f"NOT EXISTS (SELECT 1 FROM withheld_records w"
            f" WHERE w.track_id = {t} AND w.kind = '{kind}')")


# A track's lyric vectors as this node holds them (LYRICS-VEC-1): its own,
# or an author's sealed set. A set whose seal a shed removed (a rename, a
# merge) is held by nobody, as the analysis records are, and an author's
# sealed set replaces it. Row-level over lyrics_embeddings `l`; per track
# with {t}.
HELD_LYRICS = "(NOT l.imported OR l.signature IS NOT NULL)"
HOLDS_LYRICS = f"""EXISTS (SELECT 1 FROM lyrics_embeddings l
                     WHERE l.track_id = {{t}} AND {HELD_LYRICS})"""
# The lyric sets this node serves: an author's whole set, every chunk sealed
# and stamped, of the pinned model and the current text rule, of an LRCLIB
# text (an imported set's by its author's declaration), its terms version
# no newer than {v}, of a track the owner did not withhold. One row a
# track: (track_id, author_pubkey, its newest stamp, its terms version, the
# digest of its seals — the segments' rule over its chunks in chunk order,
# seals_digest, since 2026-12-15).
SERVED_LYRICS = f"""
    SELECT l.track_id, l.author_pubkey, max(b.worker_date) AS sealed_at,
           max(l.terms_version) AS terms_version,
           md5(string_agg(l.signature || l.batch_root, '' ORDER BY l.chunk_index)) AS seals
      FROM lyrics_embeddings l
      JOIN signing_batches b ON b.batch_root = l.batch_root
     WHERE l.signature IS NOT NULL AND l.text_source = 'lrclib'
       AND l.model_id = '{record_sig.LYRICS_MODEL_UUID}'::uuid
       AND l.text_rule = {record_sig.LYRICS_TEXT_RULE} AND l.terms_version <= {{v}}
       AND {not_withheld("lyrics_vector", "l.track_id")}
       {{where}}
     GROUP BY l.track_id, l.author_pubkey
    HAVING count(*) = max(l.chunks) AND min(l.chunks) = max(l.chunks)"""


# A served segment bundle's identity as an asker can hold it before pulling
# it: md5 over each sealed segment's signature and batch root, in segment
# order — any change of the bundle, its author, its analysis or its timestamp
# changes it. The inventory serves it (SQL) and the importer computes it from
# what it was handed (seals_digest): a bundle the gate refused is not asked
# for again while its digest stands (desktop/sync_client.py, sync_refusals).
# A lyric set's is the same rule over its chunks (SERVED_LYRICS, 2026-12-15).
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
    triples (embeddings, only those with a sealed segment, of the grid the
    pull serves — served_model) and [uuid,
    analysis_version] pairs (audio_features, instruments), so peers can
    re-pull rows produced by an older analysis methodology — existence alone
    never delivers upgrades; `tracks` is the asked uuids any of them names.
    The segment count lets a peer see how dense this node's grid is
    (densification / "deepen analysis" planning). An embeddings row ends
    with the digest of its bundle's seals (since 2026-12-01): an asker whose
    gate refused that bundle asks for it no more (an asker older than that
    reads the leading fields alone).

    `lyrics` (since 2026-12-12, LYRICS-VEC-1) are [uuid, author, the unix
    time of its newest stamp, terms version, the digest of its seals] rows
    of the whole sealed lyric vector sets this node serves (SERVED_LYRICS),
    none before its owner accepted the terms. The digest ends the row since
    2026-12-15 (LYRIC-SEALS-1), as the embeddings row's does: an asker whose
    gate refused that set asks for it no more, and an asker older than that
    reads the leading four fields by index (sync_client._needed_lyrics). A
    kind the owner withheld for a track (since 2026-12-13, withheld_records)
    leaves the track out of that kind's list, as its pull leaves it out. A lyric's TEXT is no part of the protocol
    (2026-07-11): verbatim copyrighted text — every node fetches its own
    from the public source. The Last.fm-fetched layer (bios, tags,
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
             WHERE e.track_id = ANY(%s::uuid[]) AND {served_model("e")}
               AND {not_withheld("segments", "e.track_id")}
             GROUP BY e.track_id""")
    ]
    records = {}
    for category, table in (("audio_features", "audio_features"),
                            ("instruments", "track_instruments")):
        records[category] = [
            [r["track_id"], r["analysis_version"]] for r in
            q(f"""SELECT track_id::text AS track_id, analysis_version
                  FROM {table} WHERE track_id = ANY(%s::uuid[])
                    AND {_SIGNED} AND {not_withheld(category, f"{table}.track_id")}""")
        ]
    # [uuid, author, its newest stamp (unix), terms version, seals digest]:
    # what the asker's precedence and its refusals read
    # (sync_client._needed_lyrics). None while this node's owner accepted no
    # terms: it serves no lyric vector.
    accepted = terms.accepted_version(conn)
    lyrics = [] if accepted is None else [
        [r["track_id"], r["author_pubkey"], int(r["sealed_at"].timestamp()), r["terms_version"],
         r["seals"]]
        for r in q(f"""SELECT track_id::text AS track_id, author_pubkey, sealed_at, terms_version,
                              seals
                         FROM ({SERVED_LYRICS.format(v=accepted,
                                                     where="AND l.track_id = ANY(%s::uuid[])")}) x""")]
    served = {row[0] for rows in (embeddings, *records.values(), lyrics) for row in rows}
    return {"tracks": sorted(served), "embeddings": embeddings, **records, "lyrics": lyrics}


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
                   "tracks_n": 0, "instruments_n": 0, "lyrics_n": 0}

_HOLDINGS_TRACKS_SQL = f"""
    SELECT e.track_id::text FROM embeddings e
      LEFT JOIN analysis_sources s ON s.id = e.analysis_source_id
     WHERE {HELD_EMBEDDING} AND {not_withheld("segments", "e.track_id")}
    UNION SELECT track_id::text FROM audio_features
     WHERE {_SIGNED} AND {not_withheld("audio_features", "audio_features.track_id")}"""
_HOLDINGS_INSTRUMENTS_SQL = f"""
    SELECT track_id::text FROM track_instruments
     WHERE {_SIGNED} AND {not_withheld("instruments", "track_instruments.track_id")}"""


def _holdings_lyrics_sql(accepted: int) -> str:
    return f"SELECT track_id::text FROM ({SERVED_LYRICS.format(v=accepted, where='')}) x"


def holdings_version(conn) -> str:
    """Moves whenever a contributing table's row count or latest updated_at
    moves, or the seals do — a grid held only while it is sealed (a shed
    unseals segments and touches no embeddings row): the unsealed segments
    are summed from their bundles' counts (embedding_seals); a shed of a record's seal moves
    its row's updated_at; and so does the owner's withheld list (a row added
    is the newest, a row removed lowers the count). One scan per table, so
    it is checked on a timer, not per request."""
    row = db_query(conn, f"""
        SELECT (SELECT count(*) FROM embeddings) AS e,
               (SELECT count(*) FROM audio_features WHERE {_SIGNED}) AS af,
               (SELECT coalesce(sum(unsigned), 0) FROM embedding_seals WHERE unsigned > 0) AS unsealed,
               (SELECT count(*) FROM track_instruments WHERE {_SIGNED}) AS ti,
               (SELECT count(*) FROM lyrics_embeddings WHERE {_SIGNED}) AS le,
               (SELECT coalesce(max(version), 0) FROM terms_accepted) AS terms,
               (SELECT count(*) FROM withheld_records) AS withheld,
               GREATEST((SELECT max(updated_at) FROM embeddings),
                        (SELECT max(updated_at) FROM audio_features),
                        (SELECT max(updated_at) FROM track_instruments),
                        (SELECT max(updated_at) FROM lyrics_embeddings),
                        (SELECT max(withheld_at) FROM withheld_records)) AS latest
    """)[0]
    counts = [int(row[k]) for k in ("e", "af", "unsealed", "ti", "le", "terms", "withheld")]
    latest = int(row["latest"].timestamp()) if row["latest"] else 0
    return ".".join(str(n) for n in counts) + f".{latest}"


# A published filter's version — this node's is its counts and a time, or a
# digest — as an asker takes one: it keeps it beside the filter.
VERSION_CHARS = 200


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
    filter, "lyrics": filter} — `lyrics` the tracks whose lyric vectors it
    serves (SERVED_LYRICS), published only once its owner accepted the
    terms. `have` is the version the caller already holds — an unchanged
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
                accepted = terms.accepted_version(conn)
                lyrics = (_build_filter(conn, _holdings_lyrics_sql(accepted))
                          if accepted is not None else None)
                payload = {"version": version, "tracks": tracks.to_dict(),
                           "instruments": instruments.to_dict()}
                if lyrics is not None:
                    payload["lyrics"] = lyrics.to_dict()
                _holdings.update(
                    version=version, tracks_n=tracks.n, instruments_n=instruments.n,
                    lyrics_n=lyrics.n if lyrics is not None else 0, payload=payload,
                )
                logger.info(
                    f"Holdings filter rebuilt: {tracks.n} tracks + "
                    f"{instruments.n} with instruments + "
                    f"{lyrics.n if lyrics is not None else 0} with lyric vectors, "
                    f"{sum(len(f.bits) for f in (tracks, instruments, lyrics) if f) // 1024} KB, "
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
            "instruments": _holdings["instruments_n"], "lyrics": _holdings["lyrics_n"]}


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

def _pull_simple(conn, category: str, sql: str, params: list,
                 post_process=None, own=None) -> dict:
    """Common handler for the sealed plain-row categories.

    Every SELECT here MUST carry the four seal columns plus fetched_at, and
    every row MUST arrive with the signing_batches rows its root names —
    a seal the importer cannot check is a seal it has to drop, and a record
    that arrives unsealed is a record nobody can be held to. The launcher
    used to serve these categories payload-only, which silently stripped
    authorship from everything a peer pulled from it.

    Rows without a seal are not served at all (see _SEALED_ONLY)."""
    if not params[0]:
        return {"category": category, "items": [], "batches": {}, "authors": {}}
    if len(params[0]) > PULL_MAX_UUIDS:
        raise ValueError(f"a pull is capped at {PULL_MAX_UUIDS} tracks per request")
    rows = db_query(conn, sql, params)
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

# A sealed row's proof is no longer than a proof can be, as text
# (record_sig.PROOF_MAX_STEPS steps, each `["<64 hex>", "L"], `): one stored
# before the gate read the proof's text could be of any size, and is neither
# served nor carried. The size it is stored in is read first, and only a
# small one is read whole.
_PROOF_FITS = (f"CASE WHEN pg_column_size({{t}}.merkle_proof) > {96 * record_sig.PROOF_MAX_STEPS} "
               f"THEN false ELSE octet_length({{t}}.merkle_proof::text) "
               f"<= {75 * record_sig.PROOF_MAX_STEPS} END")
# A segment of a pull's answer beside its proof: 2,732 characters of vector,
# 256 of seal, the names.
_SEGMENT_JSON_BYTES = 3100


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


def pull_segments(conn, uuids: list[str], own=None, max_bytes: Optional[int] = None) -> dict:
    """Per-track CLAP segment bundles with their seals — the signed, synced
    unit (the importer derives the mean locally; see record_sig.py): one a
    track, its grid of the pinned model (served_model). Vectors
    travel as base64 of the canonical float32-LE bytes so vector_hash verifies
    over the received bytes with no float re-derivation. The response-level
    `batches` map carries each seal's Worker timestamp so the full chain
    travels with the records and survives relay; `authors`, each author's
    certificate.

    `max_bytes` (a network's answer; a file of the owner's has none) holds
    whole bundles, by track, while their JSON fits it: the asker imports
    those and asks for the rest at its next sync, as for any gap. One that
    fits no answer is left out before the count, not in the others' way."""
    if not uuids:
        return {"category": "segments", "items": [], "batches": {}, "authors": {}}
    if len(uuids) > PULL_MAX_UUIDS:
        raise ValueError(f"a pull is capped at {PULL_MAX_UUIDS} tracks per request")

    rows = db_query(
        conn,
        f"""WITH held AS (
                SELECT e.id, sum(size.bytes) OVER (ORDER BY e.track_id) AS upto
                  FROM embeddings e
                  LEFT JOIN analysis_sources s ON s.id = e.analysis_source_id
                 CROSS JOIN LATERAL (
                       SELECT bool_and(p.fits) AS fits,
                              sum({_SEGMENT_JSON_BYTES} + CASE WHEN p.fits
                                  THEN octet_length(es.merkle_proof::text) END) AS bytes
                         FROM embedding_segments es
                        CROSS JOIN LATERAL (SELECT {_PROOF_FITS.format(t="es")} AS fits) p
                        WHERE es.embedding_id = e.id{_SEALED_ONLY.format(t="es")}) size
                 WHERE e.track_id = ANY(%s::uuid[]) AND {served_model("e")} AND size.fits
                   AND size.bytes <= COALESCE(%s, size.bytes)
                   AND NOT {off_grid_sql()}
                   AND {not_withheld("segments", "e.track_id")})
            SELECT e.track_id::text AS track_uuid,
                   em.id::text AS model_uuid, em.name AS model_name,
                   e.analysis_version,
                   es.segment_index, es.vector::text AS vec,
                   es.author_pubkey, es.signature, es.batch_root, es.merkle_proof,
                   {_PROVENANCE_COLS}
            FROM held
            INNER JOIN embeddings e ON e.id = held.id
            INNER JOIN embedding_models em ON em.id = e.model_id
            INNER JOIN embedding_segments es ON es.embedding_id = e.id
            LEFT JOIN analysis_sources s ON s.id = e.analysis_source_id
            WHERE held.upto <= COALESCE(%s, held.upto){_SEALED_ONLY.format(t="es")}
            ORDER BY e.track_id, es.segment_index""",
        [uuids, max_bytes, max_bytes],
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
                record_sig.vector_to_bytes(record_sig.vector_text_values(r["vec"]))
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
    authorship intact. A track withheld for the category is left out."""
    if not uuids:
        return {"category": category, "items": [], "batches": {}, "authors": {}}
    if len(uuids) > PULL_MAX_UUIDS:
        raise ValueError(f"a pull is capped at {PULL_MAX_UUIDS} tracks per request")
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
              {_SEALED_ONLY.format(t="a")} AND {_PROOF_FITS.format(t="a")}
              AND {not_withheld(category, "a.track_id")}""",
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


def pull_track_mbids(conn, track_uuids: list[str], own=None,
                     max_rows: Optional[int] = None) -> dict:
    """Sealed track↔recording bindings (carry v3), at most `max_rows` in a
    network's answer. One stored with a time that is no date of ours
    (wire.readable_sql) is not served."""
    return _pull_simple(
        conn, "track_mbids",
        f"""SELECT tm.track_id::text AS track_uuid,
                   tm.recording_mbid::text AS recording_mbid,
                   tm.confidence::text AS confidence, tm.matcher_version,
                   tm.created_at AS fetched_at, tm.author_pubkey,
                   tm.signature, tm.batch_root, tm.merkle_proof
            FROM track_mbids tm
            WHERE tm.track_id = ANY(%s::uuid[])
            {_SEALED_ONLY.format(t='tm')} AND {_PROOF_FITS.format(t='tm')}
              AND tm.created_at = {wire.readable_sql('tm.created_at')}
            LIMIT %s""",
        [track_uuids, max_rows], own=own,
    )


# One writer of a track's lyric set at a time: the importer of a peer's
# set and the node's own lyrics pass each take it, by track in one order,
# before they read what the track holds — under READ COMMITTED neither sees
# the other's uncommitted rows, and the two would leave a set of both
# (LYRICS-VEC-1). A transaction's lock; `{tracks}` is the uuids' text array.
LYRIC_SET_LOCK = 0x4C59
LOCK_LYRIC_SETS = (f"SELECT count(pg_advisory_xact_lock({LYRIC_SET_LOCK}, hashtext(t))) "
                   "FROM (SELECT t FROM unnest({tracks}) t ORDER BY t) x")


# Whether this node searches lyrics, as the backend's profile resolved it at
# its start (a launcher's process runs no profile of its own, as for the
# quiet hours: load_meter.QUIET_SETTING): the launcher's walk reads it.
SEARCHES_LYRICS_SETTING = "lyrics.searches"


def pulls_lyrics(conn, searches: bool) -> bool:
    """Whether this node asks peers for lyric vectors: it searches them
    (`searches`, its profile runs the text model — a Nano never asks) and
    its owner accepted the network's terms (LEGAL-TERMS-1 § 4), whose
    statement the pull carries."""
    return searches and terms.accepted_version(conn) is not None


def pull_lyrics_vectors(conn, uuids: list[str], own=None, terms_version: Optional[int] = None) -> dict:
    """Per-track lyric vector sets with their seals (record_sig
    .lyrics_vector_payload) — the vector as base64 of its half-precision
    bytes, the text's hash and nothing of the text. Only for an asker whose
    terms statement checked out (`terms_version`, the newest it accepted,
    terms.verified_version) and only from a node whose own owner accepted
    the terms: the sets SERVED_LYRICS names, none sealed under a version
    newer than the asker's. `batches` and `authors` as every sealed pull."""
    empty = {"category": "lyrics_vectors", "items": [], "batches": {}, "authors": {}}
    if not uuids or terms_version is None or terms.accepted_version(conn) is None:
        return empty
    if len(uuids) > PULL_MAX_UUIDS:
        raise ValueError(f"a pull is capped at {PULL_MAX_UUIDS} tracks per request")
    rows = db_query(
        conn,
        f"""SELECT l.track_id::text AS track_uuid, l.author_pubkey, l.chunk_index, l.chunks,
                   l.vector::text AS vec, l.text_sha256, l.text_rule,
                   l.precision::text AS precision, l.terms_version,
                   l.signature, l.batch_root, l.merkle_proof
              FROM ({SERVED_LYRICS.format(v=int(terms_version),
                                          where="AND l.track_id = ANY(%s::uuid[])")}) x
              JOIN lyrics_embeddings l ON l.track_id = x.track_id
                                      AND l.author_pubkey = x.author_pubkey
             WHERE NOT EXISTS (SELECT 1 FROM lyrics_embeddings o
                                WHERE o.track_id = l.track_id AND o.author_pubkey = l.author_pubkey
                                  AND NOT {_PROOF_FITS.format(t="o")})
             ORDER BY l.track_id, l.author_pubkey, l.chunk_index""",
        [uuids],
    )
    items: dict = {}                       # one set an author: a track may hold two
    for r in rows:
        item = items.get((r["track_uuid"], r["author_pubkey"]))
        if item is None:
            item = items[(r["track_uuid"], r["author_pubkey"])] = {
                "track_uuid": r["track_uuid"], "author_pubkey": r["author_pubkey"],
                "model_uuid": record_sig.LYRICS_MODEL_UUID,
                "text_sha256": r["text_sha256"], "text_rule": r["text_rule"],
                "precision": r["precision"], "chunks": r["chunks"],
                "terms_version": r["terms_version"], "vectors": []}
        item["vectors"].append({
            "i": r["chunk_index"],
            "v": base64.b64encode(record_sig.halfvec_to_bytes(
                record_sig.vector_text_values(r["vec"]))).decode("ascii"),
            "signature": r["signature"], "batch_root": r["batch_root"],
            "proof": r["merkle_proof"]})
    roots = {r["batch_root"] for r in rows}
    return {"category": "lyrics_vectors", "items": list(items.values()),
            "batches": _batches_map(conn, roots),
            "authors": slice_trust.author_entries(conn, {r["author_pubkey"] for r in rows}, own)}


# Map category name -> pull function, as a peer is answered (a pull, a push)
PULL_HANDLERS = {
    "segments": partial(pull_segments, max_bytes=PULL_ANSWER_MAX_BYTES),
    "audio-features": pull_audio_features,
    "audio_features": pull_audio_features,
    "instruments": pull_instruments,
    "track-mbids": partial(pull_track_mbids, max_rows=PULL_MAX_BINDINGS),
    "track_mbids": partial(pull_track_mbids, max_rows=PULL_MAX_BINDINGS),
    "lyrics-vectors": pull_lyrics_vectors,
}
# The categories whose pull carries the asker's terms statement (terms.HEADER):
# a route answers them only to a signed request whose statement checks out.
TERMS_GATED = frozenset({"lyrics-vectors"})


# ---------------------------------------------------------------------------
# DHT-related queries
# ---------------------------------------------------------------------------

def get_enriched_artist_uuids(conn) -> list[str]:
    """
    Return artist UUIDs that have at least 1 track with embedding or audio_features.
    Used for the LAN-discovery enriched counter, NOT for DHT announcing —
    announcing scales with the node key + a rare tail (see dht_service).
    """
    # Driven from the analysed tracks (tens of thousands) into track_artists
    # by its key, never from track_artists' millions of phantom rows: the
    # OFFSET 0 keeps the probe a probe, where the planner would rather hash
    # the analysed tracks and scan track_artists whole (the master's copy,
    # 2026-12-11: 3.9 M rows read for 45 k, 176 ms warm vs 103 ms).
    rows = db_query(
        conn,
        """SELECT DISTINCT ta.artist_id::text AS artist_uuid
           FROM (SELECT track_id FROM embeddings
                 UNION SELECT track_id FROM audio_features) x
           CROSS JOIN LATERAL (SELECT t.artist_id FROM track_artists t
                                WHERE t.track_id = x.track_id OFFSET 0) ta""",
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

# The tracks whose first-hand analysis this node holds sealed — a segment
# signed and stamped, counted in its bundle's embedding_seals row, of the grid
# the pull serves (served_model): what the offer draws from
# (get_pushable_tracks), and what offer_is_cut counts.
_FIRST_HAND_SEALED = f"""
    SELECT DISTINCT e.track_id
      FROM embeddings e
      JOIN analysis_sources s ON s.id = e.analysis_source_id
      JOIN embedding_seals z ON z.embedding_id = e.id
     WHERE NOT s.imported AND z.stamped > 0 AND {served_model("e")}"""


def offer_is_cut(conn) -> bool:
    """Whether this node may have more recordings to offer than one offer
    takes (CARRY_MAX_TRACKS, the carrier's cut): only then can what a
    carrier knows and holds change which are offered, and its filters be
    worth fetching. Counted over every first-hand sealed track, a superset
    of the candidates (get_pushable_tracks' identity gate is the offer's):
    it never says "not cut" of an offer that is."""
    return db_query(conn, f"""
        SELECT count(*) > %s AS cut FROM (
            SELECT at2.recording_mbid FROM ({_FIRST_HAND_SEALED}) m
              JOIN album_tracks at2 ON at2.track_id = m.track_id
             WHERE at2.recording_mbid IS NOT NULL
            UNION
            SELECT tm.recording_mbid FROM ({_FIRST_HAND_SEALED}) m
              JOIN track_mbids tm ON tm.track_id = m.track_id
             WHERE tm.signature IS NOT NULL) r""", [CARRY_MAX_TRACKS])[0]["cut"]


def _carrier_takes(carrier: dict, row: dict) -> list[str]:
    """The candidate's recordings worth offering a carrier, as its published
    filters (build_carry_filters) read: those it knows the track by (its
    `known` filter, keyed by the pair — what wanted_tracks would answer
    through), while it lacks at least one thing of the track this node can
    give (its `held` filters, one per carry category, as `_LACKS` reads
    them) — a binding only under a recording it knows the track by whose
    pair the binding's held part does not name (a binding lands through it,
    _held_sql), the one wanted_for_push takes. Empty when none. A known
    filter published unbounded (None) names every pair. A false positive in
    `known` offers a recording that names nothing; one in `held` leaves a
    track out while that filter stands."""
    track, known = row["track_uuid"], carrier["known"]
    recordings = [r for r in row["recordings"] if known is None or carry_pair(track, r) in known]
    if not recordings:
        return []
    held = carrier["held"]
    binding = track not in held["track_mbids"] and any(
        r in recordings and carry_pair(track, r) not in held["track_mbids"]
        for r in row["binding_recordings"])
    lacks = (track not in held["segments"]
             or (row["gives_features"] and track not in held["audio_features"])
             or (row["gives_instruments"] and track not in held["instruments"])
             or binding)
    return recordings if lacks else []


# An album no copy holds whose primary credit names an MBID its artist holds
# at 'ai': the discography minted off the AI canon's link (discography reads
# every binding), "the artist's album, MusicBrainz's group" — the verdict in
# another form, which never leaves the node (B-256; B-433, the design
# session's Q6 of 2026-12-14): not in the share's scopes, the seed's picks or
# the carry's MB-native slot. Its own use here stays; once a verified tier
# raises the link, the album travels as any other. `{a}` is the albums alias.
AI_MINTED = """(NOT EXISTS (SELECT 1 FROM album_variants av JOIN owned_files mf ON mf.album_variant_id = av.id
                            WHERE av.album_id = {a}.id)
             AND EXISTS (SELECT 1 FROM album_artists aa
                           JOIN artist_mbids am ON am.mbid = aa.mbid AND am.artist_id = aa.artist_id
                          WHERE aa.album_id = {a}.id AND aa.role = 'primary' AND am.confidence = 'ai'))"""


def get_pushable_tracks(conn, limit: int, carrier: Optional[dict] = None,
                        features: int = record_sig.FEATURES_ANALYSIS_VERSION) -> list[dict]:
    """Tracks whose FIRST-HAND, sealed audio analysis this node can
    contribute, rarest first — {track_uuid, recordings} rows; the offer
    round speaks the recordings (v4).

    The gate is the track's own, every condition load-bearing:
      * sealed segments — unsigned material must not travel at all;
      * segments the owner did not withhold (withheld_records, TERMS-1) —
        and a kind withheld beside them is no kind it gives;
      * first-hand source (analysis_sources NOT imported) — re-pushing what
        we pulled from someone else spreads nothing new and burns a
        carrier's budget;
      * a recording to name the track by — the offer round speaks MBIDs.
        Two sources, one per identity path: the canon matcher's sealed
        track_mbids binding (owned files), or a tracklist slot's
        recording_mbid (a phantom minted from MusicBrainz's tracklist — its
        slot IS the binding; a phantom never went through the matcher);
      * a trustworthy identity: either the primary artist has an MB anchor
        that is neither a phantom one (a Last.fm-name guess) nor the AI
        canon's (a judgment, never evidence; since 2026-12-14, B-433) — an
        unsplit "A feat. B" mess has none —, or the recording came off the
        MB-minted tracklist of an RG-anchored album whose group no AI gave,
        nor minted off the AI's link of its artist (AI_MINTED, 2026-12-14)
        — MB's own recording under MB's own release-group needs no artist
        guess to vouch for it, and the stream enricher already refused
        audio whose length disagreed with MB's.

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

    `limit` bounds the recordings the rows name together — what an offer
    carries, and the carrier reads no further (CARRY_MAX_TRACKS); a track
    whose recordings would pass it is left for a smaller one. Until
    2026-12-08 it bounded the tracks, and a track of two recordings could
    push a rarer one's past the carrier's cut, every round.

    `carrier`: the filters the carrier publishes (build_carry_filters, read
    by read_carry_filters). Since 2026-12-08 (CARRY-OFFER-1) a candidate it
    would not answer for, or holds everything of that this node can give,
    is left out before the cut, and a row names only the recordings the
    carrier knows the track by (_carrier_takes), so the offer reaches past
    both, rarest first. Until then the cut came first: a carrier holding or
    not knowing those `limit` answered nothing, every round, and the rest of
    the list was never offered to anyone. The rows come sorted from the
    query and are only tested here — a Bloom filter is no SQL predicate.

    `features`: the newest features method the carrier takes
    (features_taken). A record of a later one is none this node can give it:
    counted as given, a carrier a release behind, which refuses it, would
    lack it for good, and the same rarest tracks would fill every offer."""
    if limit <= 0:
        return []
    sql = f"""WITH mine AS ({_FIRST_HAND_SEALED}),
           slots AS (
               SELECT m.track_id,
                      coalesce(bool_or(at2.recording_mbid IS NOT NULL
                                       AND al.musicbrainz_id IS NOT NULL
                                       AND al.mb_match_confidence IS DISTINCT FROM 'ai'
                                       AND NOT {AI_MINTED.format(a="al")}), false) AS mb_native,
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
                           WHERE a.track_id = t.id AND a.analysis_version <= {features:d}
                             {_SEALED_ONLY.format(t="a")})
                     AND {not_withheld("audio_features", "t.id")} AS gives_features,
                  EXISTS (SELECT 1 FROM track_instruments a
                           WHERE a.track_id = t.id{_SEALED_ONLY.format(t="a")})
                     AND {not_withheld("instruments", "t.id")} AS gives_instruments,
                  coalesce((SELECT array_agg(a.recording_mbid::text) FROM track_mbids a
                             WHERE a.track_id = t.id{_SEALED_ONLY.format(t="a")}),
                           '{{}}') AS binding_recordings
             FROM slots sn
             JOIN tracks t         ON t.id = sn.track_id
             JOIN track_artists ta ON ta.track_id = t.id AND ta.role = 'primary'
             LEFT JOIN artist_bios ab ON ab.artist_id = ta.artist_id
            WHERE {not_withheld("segments", "t.id")}
              AND (sn.mb_native
                   OR EXISTS (SELECT 1 FROM artist_mbids am
                               WHERE am.artist_id = ta.artist_id
                                 AND am.confidence NOT IN ('phantom', 'ai')))
              AND (cardinality(sn.slot_recordings) > 0
                   OR EXISTS (SELECT 1 FROM track_mbids tm
                               WHERE tm.track_id = t.id
                                 AND tm.signature IS NOT NULL))
            GROUP BY t.id, sn.slot_recordings
            ORDER BY MAX(ab.listeners) ASC NULLS FIRST, t.id"""
    offer, named = [], set()

    def take(row: dict, recordings: list) -> None:
        if recordings and len(named.union(recordings)) <= limit:
            named.update(recordings)
            offer.append({**row, "recordings": recordings})

    if carrier is None:
        # each track names one recording at least: `limit` tracks are enough
        for row in db_query(conn, sql + " LIMIT %s", [limit]):
            take(dict(row), row["recordings"])
        return offer
    # A holdable server-side cursor, as the holdings filter streams: the
    # whole list is made at its declaration (~36 000 rows on the master),
    # and read in order until the offer is full.
    with conn.cursor(name="sautium_carry_offer", withhold=True,
                     cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.itersize = 2000
        cur.execute(sql)
        for row in cur:
            take(dict(row), _carrier_takes(carrier, row))
            if len(named) == limit:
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


# What a track lacks, per carry category: no held record of it (HOLDS_*) —
# the carry filters' held test; the offer's answer and a push's admission
# make it through the recording a track is reached by (_lacks_through).
_LACKS = {
    "segments": "NOT " + HOLDS_SEGMENTS,
    "audio_features": "NOT " + HOLDS_FEATURES,
    "instruments": "NOT " + HOLDS_INSTRUMENTS,
    # any binding is held, of whatever matcher: as for the analysis records
    # (HELD_RECORD), the planner asks for nothing the importer would drop —
    # a peer's older binding pushed again would be — and a newer one replaces
    # an older imported one when a share or the seed brings it
    # (_import_track_mbids; the walk pulls no binding). A binding is keyed by
    # its recording (track_mbids' primary key), so a track lacks one only
    # while a recording of its places is bound to no track here; through a
    # given recording, _BINDING_LACKED — the carry asks for no upgrade of a
    # binding here, the track's or another's of the same recording.
    "track_mbids": """(NOT EXISTS (SELECT 1 FROM track_mbids tm WHERE tm.track_id = {t})
                       AND EXISTS (SELECT 1 FROM album_tracks at2
                                    WHERE at2.track_id = {t} AND at2.recording_mbid IS NOT NULL
                                      AND NOT EXISTS (SELECT 1 FROM track_mbids tm
                                                       WHERE tm.recording_mbid = at2.recording_mbid)))""",
}

# A binding the track {t} lacks through the recording {r} it is known by:
# neither the track nor the recording is bound here. The answer, a push's
# admission and the known filter read it by the pair. Until 2026-12-19 they
# read the track alone, and a MusicBrainz slot whose recording this node's
# own file binds under the file's title ("Super Charger Heaven" beside the
# slot's "Super‐Charger Heaven": 975 such pairs on the master's copy) was
# asked for a binding the importer then kept out — both sides carried the
# same 86 and 40 bindings every walk (B-487).
_BINDING_LACKED = """NOT EXISTS (SELECT 1 FROM track_mbids tm
                                  WHERE tm.track_id = {t} OR tm.recording_mbid = {r})"""


def _lacks_through(category: str, t: str, r: str) -> str:
    """What the track `t` lacks of `category` through the recording `r` it
    is known by (uuid expressions): a binding of that very recording
    (_BINDING_LACKED), or a record — which names no recording (_LACKS)."""
    if category == "track_mbids":
        return _BINDING_LACKED.format(t=t, r=r)
    return _LACKS[category].format(t=t)


def wanted_for_push(conn, category: str, items: list, budget: int) -> list:
    """Of the items a peer PUSHED, the ones this node takes — what its own
    answer to an offer (wanted_tracks) would have named: a track this node
    knows by a recording MBID, a tracklist slot's or its own binding's — for
    a binding, that very recording, which only a slot's can name (a track
    with a binding of its own lacks none), bound to no track here
    (_BINDING_LACKED) —,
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
               AND {_lacks_through(category, "p.id", "p.rec")})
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


# The (track, recording) pairs an offered recording names here: a tracklist
# slot (MusicBrainz's places) or the track's own binding (track_mbids — an
# owned file's, which has no slot where its album holds none). `recording` is
# the condition on the recording column, {r}. What wanted_tracks matches, and
# what the carry's `known` filter is drawn from: one fragment, so the two
# cannot part.
def _recorded_tracks(recording: str) -> str:
    return f"""SELECT at2.track_id, at2.recording_mbid AS recording FROM album_tracks at2
                WHERE at2.recording_mbid IS NOT NULL
                  AND {recording.format(r="at2.recording_mbid")}
               UNION
               SELECT tm.track_id, tm.recording_mbid FROM track_mbids tm
                WHERE {recording.format(r="tm.recording_mbid")}"""


# A matched track's standing: owned, carried here already, or holding
# analysis of this node's own.
def _standing(t: str) -> str:
    return (f"EXISTS (SELECT 1 FROM owned_files f WHERE f.track_id = {t}) AS owned, "
            f"{_CARRIED.format(t=t)} AS carried, {_OWN_ANALYSIS.format(t=t)} AS own_analysis")


# Of the matched tracks, the ones an answer names whatever the room (%(p)s:
# the phantom layer is on) — the room is for the rest of the phantoms. The
# carry's `known` filter evaluates these same two over the same standing
# (_known_sql): a change here is a change there.
_TAKEN = "owned OR ((carried OR own_analysis) AND %(p)s)"
_ROOMED = "NOT owned AND NOT carried AND NOT own_analysis AND %(p)s"


def carry_budget(conn) -> int:
    """`sync.carry_limit` — how many foreign tracks this node is willing to
    hold; an absent row is the shipped default, a null 0. Raises when it
    cannot be read."""
    rows = db_query(conn, "SELECT value FROM user_settings WHERE key = 'sync.carry_limit'")
    if not rows:
        return CARRY_DEFAULT_BUDGET
    return int(rows[0]["value"]) if rows[0]["value"] is not None else 0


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
    as the carry filters (build_carry_filters), drawn from the same fragments."""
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
                c AS (SELECT t.track_id, {_standing("t.track_id")}
                        FROM (SELECT DISTINCT track_id FROM m) t)
           SELECT track_id::text AS track_uuid FROM c WHERE {_TAKEN}
           UNION ALL
           (SELECT track_id::text FROM c WHERE {_ROOMED}
             ORDER BY track_id LIMIT %(room)s)""",
        {"m": mbids, "p": phantom_layer_on(conn), "room": max(room, 0)},
    )
    uuids = [r["track_uuid"] for r in matched]
    if not uuids:
        return empty

    # what each lacks through a recording the offer named it by: a binding
    # only of that recording (_lacks_through) — in the order matched (the
    # taken first), which the pusher's parts follow
    out = dict(empty)
    for category in CARRY_CATEGORIES:
        out[category] = [r["track_uuid"] for r in db_query(
            conn,
            f"""SELECT m.track_id::text AS track_uuid
                  FROM ({_recorded_tracks("{r} = ANY(%(m)s::uuid[])")}) m
                 WHERE m.track_id = ANY(%(u)s::uuid[])
                   AND {_lacks_through(category, "m.track_id", "m.recording")}
                 GROUP BY m.track_id
                 ORDER BY array_position(%(u)s::uuid[], m.track_id)""",
            {"m": mbids, "u": uuids})]
    return out


# The carry filters (CARRY-OFFER-1, 2026-12-08): what a carrier publishes so a
# pusher can leave out, before it cuts its rarest, what the answer would never
# name — Bloom filters:
#   * `known` — the (track, recording) pairs an offer reaches (_recorded_tracks)
#     whose track an answer would name (_TAKEN, and _ROOMED while the carry
#     room is not spent) and that lacks some category through that recording.
#     Keyed by the pair (carry_pair): an offer reaches a track only through a
#     recording the track is known by here, and a binding lands only under
#     one bound to no track here (_lacks_through);
#   * `held` — per carry category, the tracks that do not lack it (_LACKS);
#     a binding's, and the pairs no binding lands through (_held_sql).
# Built off the requests that ask, one pass at a time on its own thread and
# connection (_carry_filters_upkeep): a request is answered from the last
# build and starts the next pass when the last is _HOLDINGS_RECHECK_S old; a
# carry import that landed starts one at once while a pusher asked within
# _ASKED_HORIZON_S (carry_filters_moved), its held part rebuilt whatever its
# trigger shows, so the pusher's next round reads what it took. A pass rebuilds a part when what it
# is drawn from moved — the carrier's switches, its tables' rows —, the large
# known part at most every _KNOWN_REBUILD_MIN_S unless a switch moved. A
# part's version is its content's digest, so a rebuild that changed nothing
# keeps every pusher's copy, and a version says nothing of the counts behind
# it. A known part past _KNOWN_MAX_BYTES is published as unbounded ("pairs":
# null): the pusher then reads the held part alone, and the reply stays
# within the pusher's bound (api_client._PEER_BOUNDS, 16 MiB).
CARRY_FILTERS_FPR = HOLDINGS_FPR
_KNOWN_REBUILD_MIN_S = 3600
# ~7.8M pairs at 1 %: 12 MiB as base64, the held parts in the rest of 16 MiB
# — which holds them to ~650k tracks a category (the master: 42k, 2026-12-08)
_KNOWN_MAX_BYTES = 9 * 1024 * 1024
# A landed push rebuilds the held part only for a carrier a pusher read within
# this: a walk asks again every half hour (AUTO_SYNC_INTERVAL_DEFAULT_MIN).
_ASKED_HORIZON_S = 3600
# A carry category's held filter is drawn from the table holding its records;
# a binding's, from the bindings and the places of a bound recording (a track
# whose every recording another track binds lacks none), and holds the pairs
# no binding lands through as well (_held_sql).
_HELD_FROM = {"segments": "embeddings", "audio_features": "audio_features",
              "instruments": "track_instruments",
              "track_mbids": """(SELECT tm.track_id FROM track_mbids tm
                                 UNION ALL
                                 SELECT at2.track_id FROM track_mbids tm
                                   JOIN album_tracks at2 ON at2.recording_mbid = tm.recording_mbid)"""}
# The tables whose rows a part is drawn from (_LACKS, _standing,
# _recorded_tracks): their row counts and writes move when it may have.
_HELD_TABLES = ("embeddings", "embedding_segments", "analysis_sources", "media_files",
                "audio_features", "track_instruments", "track_mbids")
_KNOWN_TABLES = _HELD_TABLES + ("album_tracks", "hqp_library_files")
# The binding's held part reads the places too, by their writes alone: a
# count of album_tracks (3.7 M rows on the master's copy, 0.25 s) each pass
# would buy only the statistics' few seconds.
_HELD_WRITTEN = ("album_tracks",)
# Every track _standing can flag: an owned one, or one with analysis of any
# source (_CARRIED, _OWN_ANALYSIS). Any other track is neither owned, carried
# nor holding analysis — _TAKEN false, _ROOMED the phantom layer.
_MAY_BE_TAKEN = ("(SELECT track_id FROM owned_files"
                 + "".join(f" UNION SELECT track_id FROM {t}" for t in _ANALYSIS_TABLES) + ")")
# The pair key, as carry_pair makes it.
_PAIR = "md5({t}::text || ':' || {r}::text)::uuid::text"


class CarryFiltersPending(Exception):
    """No carry filters built yet: the first build is under way."""


def _carry_filters_state() -> dict:
    return {"known": {"trigger": None, "built_at": 0.0, "version": None, "payload": None},
            "held": {"trigger": None, "built_at": 0.0, "version": None, "payload": None},
            "checked_at": None, "asked_at": None, "thread": None, "running": False,
            "dirty": False, "force_held": False, "renders": {}}


_carry_filters_lock = threading.Lock()
_carry_filters: dict = _carry_filters_state()


def carry_pair(track: str, recording: str) -> str:
    """The key a `known` filter holds a (track, recording) pair under: the
    md5 of their ids' text as a uuid — _PAIR, in SQL."""
    return str(UUID(hashlib.md5(f"{track}:{recording}".encode()).hexdigest()))


def _drawn_from(conn, tables: tuple, written: tuple = ()) -> tuple:
    """What a part is drawn from, as it stands: its tables' row counts (exact
    now) and the writes ever made to them and to `written`'s (an update moves
    no count; the statistics collector shows them some seconds late)."""
    counts = db_query(conn, "SELECT " + ", ".join(
        f"(SELECT count(*) FROM {t}) AS {t}" for t in tables))[0]
    writes = db_query(conn, """SELECT coalesce(sum(n_tup_ins + n_tup_upd + n_tup_del), 0) AS n
                                 FROM pg_stat_user_tables WHERE relname = ANY(%s)""",
                      [list(tables + written)])[0]["n"]
    return tuple(counts[t] for t in tables) + (int(writes),)


def _known_sql(phantoms: bool, open_room: bool) -> tuple[str, dict]:
    """The pairs of the known part: _TAKEN, or _ROOMED while the room is
    open, over each reached track's standing — and not held whole through
    the pair (its records held, and no binding lacked through that
    recording), which no answer asks for anything of."""
    records = " AND ".join(f"NOT ({_LACKS[c].format(t='x.track_id')})"
                           for c in CARRY_CATEGORIES if c != "track_mbids")
    return f"""
        WITH r AS ({_recorded_tracks("TRUE")}),
             s AS (SELECT x.track_id, {_standing("x.track_id")} FROM {_MAY_BE_TAKEN} x),
             records AS (SELECT DISTINCT x.track_id FROM embeddings x WHERE {records}),
             c AS (SELECT r.track_id, r.recording,
                          coalesce(s.owned, false) AS owned,
                          coalesce(s.carried, false) AS carried,
                          coalesce(s.own_analysis, false) AS own_analysis
                     FROM r LEFT JOIN s ON s.track_id = r.track_id
                    WHERE NOT EXISTS (SELECT 1 FROM records w WHERE w.track_id = r.track_id
                                         AND NOT ({_lacks_through("track_mbids", "r.track_id",
                                                                  "r.recording")})))
        SELECT {_PAIR.format(t="track_id", r="recording")} FROM c
         WHERE ({_TAKEN}) OR (({_ROOMED}) AND %(open)s)""", {"p": phantoms, "open": open_room}


def _held_sql(category: str) -> str:
    """The keys of a category's held part: the tracks that do not lack it
    (_LACKS). A binding's holds the pairs no binding lands through as well —
    a place whose recording another track binds here (_BINDING_LACKED) —, so
    a track that lacks one through another of its places is offered for that
    place alone (_carrier_takes); a reader of the tracks alone (0.3.14 and
    before) reads what it read."""
    held = f"""SELECT DISTINCT x.track_id::text FROM {_HELD_FROM[category]} x
                WHERE NOT ({_LACKS[category].format(t="x.track_id")})"""
    if category != "track_mbids":
        return held
    return f"""{held}
        UNION ALL
        SELECT DISTINCT {_PAIR.format(t="at2.track_id", r="at2.recording_mbid")}
          FROM album_tracks at2 JOIN track_mbids tm ON tm.recording_mbid = at2.recording_mbid
         WHERE tm.track_id <> at2.track_id"""


def _filter_of(conn, sql: str, params=None, max_bytes: Optional[int] = None) -> Optional[BloomFilter]:
    """The filter of `sql`'s ids; None, unscanned, when its bits would pass
    `max_bytes`."""
    capacity = db_query(conn, f"SELECT count(*) AS n FROM ({sql}) u", params)[0]["n"]
    bf = BloomFilter.sized(max(int(capacity), 1000), CARRY_FILTERS_FPR)
    if max_bytes is not None and len(bf.bits) > max_bytes:
        return None
    with conn.cursor(name="sautium_carry_filter", withhold=True) as cur:
        cur.itersize = 50_000
        cur.execute(sql, params)
        bf.update(uid for (uid,) in cur)
    return bf


def _digest(filters: dict) -> str:
    h = hashlib.sha256()
    for name in sorted(filters):
        f = filters[name]
        if f is None:
            h.update(f"{name}:unbounded:".encode())
            continue
        h.update(f"{name}:{f.m}:{f.k}:".encode())
        h.update(f.bits)
    return h.hexdigest()[:32]


def build_carry_filters(conn, state: Optional[dict] = None, force_held: bool = False) -> None:
    """One pass of the carry filters' upkeep (see above) over `state` (the
    module's); `force_held`: the held part rebuilt whatever its trigger
    shows — an import that replaced rows moves no count, and the writes
    reach the statistics a moment late. Nothing is published by a carrier
    that carries nothing (limit 0): its parts are empty. Raises on a failed
    read — nothing is rebuilt from one."""
    state = state or _carry_filters
    budget = carry_budget(conn)
    carrying = budget > 0
    phantoms = carrying and phantom_layer_on(conn)
    open_room = phantoms and budget - count_carried_tracks(conn) > 0
    switches = (carrying, phantoms, open_room)
    for part, tables, written in (("known", _KNOWN_TABLES, ()),
                                  ("held", _HELD_TABLES, _HELD_WRITTEN)):
        kept = state[part]
        if (part == "known" and kept["trigger"] is not None and kept["trigger"][0] == switches
                and time.monotonic() - kept["built_at"] < _KNOWN_REBUILD_MIN_S):
            continue
        trigger = (switches, _drawn_from(conn, tables, written) if carrying else None)
        if trigger == kept["trigger"] and not (part == "held" and force_held):
            continue
        t0 = time.monotonic()
        if not carrying:
            filters = {k: BloomFilter.sized(1000, CARRY_FILTERS_FPR)
                       for k in (("pairs",) if part == "known" else CARRY_CATEGORIES)}
        elif part == "known":
            filters = {"pairs": _filter_of(conn, *_known_sql(phantoms, open_room),
                                           max_bytes=_KNOWN_MAX_BYTES)}
            if filters["pairs"] is None:
                logger.warning("Carry filter 'known' unbounded: its pairs pass what a reply "
                               "carries — pushers read the held part alone")
        else:
            filters = {c: _filter_of(conn, _held_sql(c)) for c in CARRY_CATEGORIES}
        version = _digest(filters)
        payload = {"version": version,
                   **{k: None if f is None else f.to_dict() for k, f in filters.items()}}
        with _carry_filters_lock:
            if version != kept["version"]:
                state["renders"].clear()
            kept.update(trigger=trigger, built_at=time.monotonic(), version=version,
                        payload=payload)
        built = [f for f in filters.values() if f is not None]
        logger.info(f"Carry filter '{part}' rebuilt: {sum(f.n for f in built)} "
                    f"entries, {sum(len(f.bits) for f in built) // 1024} KB, "
                    f"{time.monotonic() - t0:.1f}s")


def _carry_filters_upkeep(connect, state: dict) -> None:
    """Passes until none was asked for meanwhile (`dirty`)."""
    while True:
        with _carry_filters_lock:
            force_held, state["force_held"] = state["force_held"], False
        try:
            with connect() as conn:
                build_carry_filters(conn, state, force_held)
        except Exception as e:
            logger.error(f"Carry filters not rebuilt: {e}")
        with _carry_filters_lock:
            if not state["dirty"]:
                state["running"] = False
                return
            state["dirty"] = False


def _start_upkeep(connect) -> None:
    """The next pass, now — after the running one when one runs. Under
    _carry_filters_lock."""
    state = _carry_filters
    state["checked_at"] = time.monotonic()
    if state["running"]:
        state["dirty"] = True
        return
    state["dirty"] = False
    thread = threading.Thread(target=_carry_filters_upkeep, args=(connect, state),
                              name="carry-filters", daemon=True)
    thread.start()          # its first look at the state waits for this lock
    state["running"], state["thread"] = True, thread


def carry_filters_moved(connect) -> None:
    """A carry import landed here: what the held part is drawn from moved,
    so the next pass starts now and rebuilds it — the pusher's next round
    reads what it took, however rarely this node is asked. Only while a
    pusher read the filters within _ASKED_HORIZON_S: pushers that never
    ask (older ones) make no passes. The import stands whatever happens
    here: a pass that cannot start is logged, the next request's starts."""
    with _carry_filters_lock:
        asked = _carry_filters["asked_at"]
        if asked is None or time.monotonic() - asked > _ASKED_HORIZON_S:
            return
        _carry_filters["force_held"] = True
        try:
            _start_upkeep(connect)
        except RuntimeError as e:
            logger.error(f"Carry filters' pass not started: {e}")


def carry_filters_payload(known: Optional[str] = None, held: Optional[str] = None) -> dict:
    """The carry filters as last built: {"known": {"version", "pairs":
    filter}, "held": {"version", <category>: filter, ...}}. `known` / `held`
    are the versions the caller already holds — an unchanged part answers
    {"version", "unchanged": true}. CarryFiltersPending before the first
    build."""
    with _carry_filters_lock:
        return _payload(known, held)


def _payload(known, held) -> dict:
    out = {}
    for part, have in (("known", known), ("held", held)):
        state = _carry_filters[part]
        if state["payload"] is None:
            raise CarryFiltersPending()
        out[part] = ({"version": state["version"], "unchanged": True}
                     if have == state["version"] else state["payload"])
    return out


def carry_filters_answer(connect, known: Optional[str], held: Optional[str],
                         gzip_ok: bool) -> tuple[bytes, Optional[str]]:
    """A carry-filters request's answer, rendered (wire.render) — once per
    versions and form, its bytes kept. Starts the upkeep's next pass on its
    own thread when the last began _HOLDINGS_RECHECK_S ago and none runs:
    `connect()` gives that pass its connection. CarryFiltersPending before
    the first build."""
    with _carry_filters_lock:
        state = _carry_filters
        state["asked_at"] = time.monotonic()
        if not state["running"] and (state["checked_at"] is None
                                     or time.monotonic() - state["checked_at"] > _HOLDINGS_RECHECK_S):
            _start_upkeep(connect)
        payload = _payload(known, held)
        key = (payload["known"]["version"], "unchanged" in payload["known"],
               payload["held"]["version"], "unchanged" in payload["held"], gzip_ok)
        rendered = state["renders"].get(key)
    if rendered is None:
        rendered = wire.render(payload, gzip_ok)
        with _carry_filters_lock:
            if (key[0], key[2]) == (_carry_filters["known"]["version"],
                                    _carry_filters["held"]["version"]):
                _carry_filters["renders"][key] = rendered
    return rendered


def read_carry_filters(answer: dict, cached: Optional[dict]) -> dict:
    """A carrier's carry filters answer as the pusher keeps it:
    {"known": {"version", "filter"}, "held": {"version", "filters"}} — the
    known filter None when the carrier published it unbounded —, an
    unchanged part taken from `cached`. ValueError for a part that does not
    read, or an "unchanged" part the pusher does not hold."""
    out = {}
    for part in ("known", "held"):
        got = answer.get(part) if isinstance(answer, dict) else None
        if (not isinstance(got, dict) or not isinstance(got.get("version"), str)
                or len(got["version"]) > VERSION_CHARS):
            raise ValueError(f"no {part} part")
        if got.get("unchanged") is True:
            if cached is None or cached[part]["version"] != got["version"]:
                raise ValueError(f"an unchanged {part} part not held")
            out[part] = cached[part]
        elif part == "known":
            # null: the carrier's known part passes what a reply carries
            out[part] = {"version": got["version"],
                         "filter": None if "pairs" in got and got["pairs"] is None
                         else BloomFilter.from_dict(got.get("pairs"))}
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
      JOIN track_artists ta ON ta.track_id = x.track_id AND ta.role = 'primary'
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

    One test: does this node HOLD analysis for the artist's tracks — those
    he is the first artist of. A guest has no key of his own (since
    2026-12-23, B-569): every track has a first artist, whose key finds it,
    and a guest unknown to Last.fm would rank among the rarest and push a
    rare first artist out of the tail (58 of the maintainer's 150 were such).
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
# listen engages, per track.
_ENGAGED_TRACK = """(EXISTS (SELECT 1 FROM owned_files f WHERE f.track_id = {t})
                    OR EXISTS (SELECT 1 FROM listening_history lh
                                WHERE lh.track_id = {t} AND lh.completed AND NOT lh.skipped))"""
# The same as sets: the engaged tracks and the ENGAGED artists — those with
# an engaged track, the gate of every walk set that sorts by person
# (CLAUDE.md: human engagement). Driven from the engaged tracks, tens of
# thousands, never from track_artists, millions on a node with the phantom
# layer (QUERY-AUDIT-1 § 3.2).
_ENGAGED_CTES = """engaged_track AS MATERIALIZED (
        SELECT track_id FROM owned_files
        UNION
        SELECT track_id FROM listening_history WHERE completed AND NOT skipped),
    engaged AS MATERIALIZED (
        SELECT DISTINCT ta.artist_id
          FROM engaged_track x JOIN track_artists ta ON ta.track_id = x.track_id)"""
# The tracks holding every kind of audio analysis (HOLDS_SEGMENTS,
# HOLDS_FEATURES, HOLDS_INSTRUMENTS) — the gap sets' complement, driven from
# embeddings: tens of thousands of rows where the gaps are millions. Their
# artists are the only ones who can have no gap.
# A walk that pulls lyric vectors (lyrics) counts a track without them as a
# gap too.
def _done_cte(lyrics: bool) -> str:
    lyric = f"\n           AND {HOLDS_LYRICS.format(t='e.track_id')}" if lyrics else ""
    return f"""done AS MATERIALIZED (
        SELECT DISTINCT e.track_id FROM embeddings e
          LEFT JOIN analysis_sources s ON s.id = e.analysis_source_id
         WHERE {HELD_EMBEDDING}
           AND {HOLDS_FEATURES.format(t="e.track_id")}
           AND {HOLDS_INSTRUMENTS.format(t="e.track_id")}{lyric})"""


# "Has an artist a track that …", asked of a few thousand artists, is a probe
# per artist down its own tracks (the artist index), stopping at the first: a
# scalar subquery, which the planner keeps per row. Written as EXISTS it is
# pulled up into a semi-join, and from a CTE's default estimate the planner
# hashes all of track_artists for it (3.9 M rows to answer for 4 734 artists,
# measured on the master's copy, WALK-GAPS-1).
# The first artists alone, as the tail announces them (B-569).
RARE_SEARCH_SQL = f"""
    WITH {_ENGAGED_CTES}
    SELECT e.artist_id::text AS artist_uuid
      FROM engaged e
      LEFT JOIN artist_bios ab ON ab.artist_id = e.artist_id AND ab.source = 'lastfm'
     WHERE (SELECT true FROM track_artists ta              -- a probe per artist (above RARE_SEARCH_SQL)
             WHERE ta.artist_id = e.artist_id AND ta.role = 'primary'
               AND NOT {_ANALYSED}
               AND NOT {_FEATURED}
             LIMIT 1)
     ORDER BY ab.listeners ASC NULLS FIRST, e.artist_id
"""


def get_rare_search_uuids(conn) -> list[str]:
    """The artists worth an exact DHT key: ENGAGED (an owned file or a
    completed, unskipped listen — the same gate as the gap set's core and
    the similars pull) and the first on a track this node holds no analysis for, rarest
    first (the announce tail's order — the popular ones are found through
    the node key, the rare ones are what a per-artist key is for).

    Engagement is the whole point. The audio gap set alone is, on a node
    with the phantom layer, the phantom layer: thousands of artists nobody
    owns, nobody has listened to and — since a tail announces only HELD
    analysis — nobody announces. Asking the DHT for those was 47 s of dead
    traversals per run for an answer of zero, every run."""
    return [r["artist_uuid"] for r in db_query(conn, RARE_SEARCH_SQL)]


def gap_tracks_sql(phantoms: bool, lyrics: bool = False) -> str:
    """The walk's gap set, partitioned, as one statement: every track of an
    artist with a track missing analysis in ANY category — segments,
    features, instruments, partial states too (embeddings landed but
    features didn't, an author's instruments came after its sonic records)
    — as (track, core) rows, one a track. The CORE is a track of such an
    artist who is engaged, asked of every peer; the rest is the phantom
    BULK. With the phantom layer off (`phantoms` False), as the carry offer
    does, only the engaged tracks are read, all of them core, and there is
    no bulk. Both halves are priced the same way against a peer's holdings
    filter (SyncClient.run_sync); the split keeps the logs honest about
    what a run is made of.

    A track rides with its artist whether or not it lacks anything itself:
    an imported record of an older methodology is held, so no gap, and a
    peer's newer one still replaces it (KEPT_RECORD) — what the planner
    learns only of a track it asks about. Read from the complement, the
    artists every track of which holds everything (a few thousand), so the
    millions of gap rows are never sorted or hashed: one pass over
    track_artists in its key's order (WALK-GAPS-1). That order is the rows'
    too, and it is a hash of the music: the walk asks a peer about the set
    in slices of it (SyncClient._fetch_inventory), so which tracks share a
    request says nothing of which are the owner's. Whether a track holds
    everything is asked of its own rows through their indexes, never of a
    set of the held tracks, whose hash would stop fitting work_mem as the
    walk's own imports grow it. Until 2026-12-11 the
    artists were read first and sent back as a literal array, 310 611 of
    them on the master (QUERY-AUDIT-1 § 3.1).

    A walk that pulls lyric vectors (`lyrics`, LYRICS-VEC-1) counts a track
    with none as a gap too: on the master's copy the set grows by 1 936
    tracks of 3.36 M (1 868 of 42 k with the phantom layer off), and its read
    costs no more (1.4–1.6 s either way, measured 2026-12-12). A track whose
    one want is its lyric vectors is tested against a peer's lyrics filter
    alone (SyncClient._holdings_inventory, `_audio_kept`).

    The walk reads it through a server-side cursor (sync_walk.open_gaps):
    millions of rows on a node with the phantom layer."""
    if phantoms:
        rows = """
    SELECT ta.track_id AS track,             -- psycopg2 reads a uuid as its text
           bool_or(ta.artist_id IN (SELECT artist_id FROM engaged)) AS core
      FROM track_artists ta
     WHERE ta.artist_id NOT IN (SELECT artist_id FROM complete)
     GROUP BY ta.track_id
     ORDER BY ta.track_id"""
    else:                                    # an engaged track's artists are all engaged
        rows = """
    SELECT x.track_id AS track, true AS core
      FROM engaged_track x
     WHERE (SELECT true FROM track_artists ta
             WHERE ta.track_id = x.track_id
               AND ta.artist_id NOT IN (SELECT artist_id FROM complete)
             LIMIT 1)
     ORDER BY x.track_id"""
    lyric = f"\n                                AND {HOLDS_LYRICS.format(t='x.track_id')}" if lyrics else ""
    return f"""
    WITH {_done_cte(lyrics)},
         {_ENGAGED_CTES},
         complete AS MATERIALIZED (
            SELECT h.artist_id
              FROM (SELECT DISTINCT ta.artist_id
                      FROM done d JOIN track_artists ta ON ta.track_id = d.track_id) h
             WHERE (SELECT true FROM track_artists x      -- a probe per artist (above RARE_SEARCH_SQL)
                     WHERE x.artist_id = h.artist_id
                       AND NOT ({HOLDS_SEGMENTS.format(t="x.track_id")}
                                AND {HOLDS_FEATURES.format(t="x.track_id")}
                                AND {HOLDS_INSTRUMENTS.format(t="x.track_id")}{lyric})
                     LIMIT 1) IS NULL){rows}"""


# The session gap_tracks_sql runs in. Its two artist sets (engaged, complete)
# are probed once per track_artists row as hashed subplans, which never spill:
# the planner hashes one only while its ESTIMATED size fits hash_mem, else
# every row rescans the set — hours over millions of rows. Their real sizes
# are artist counts, megabytes; the estimates follow track_artists' n_distinct
# and the owned-file and listen rows, and the launcher's stock 4 MB work_mem
# gives up at ~200 k (WALK-GAPS-1 review). Pinned, not scaled from the node's
# own work_mem: 64 MB a hash node on every node, a 4 GB Pi too (enough for an
# estimate of ~1.7 M artists); sorts and the cursor's hold store spill at
# 4 MB, as they do anyway.
GAP_SET_SESSION = "SET work_mem = '4MB'; SET hash_mem_multiplier = 16"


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


def get_incomplete_since(conn, since, phantoms: bool, lyrics: bool = False) -> list[dict]:
    """The tracks written here at or after `since` (gaps_at's instant: a mint,
    the canon's re-key of an id, any change of the row) that miss analysis in
    any category, as (track, core) rows — gap_tracks_sql's split read off those
    tracks alone: a track of an engaged artist is the core (with the phantom
    layer off, only one an owned file or a completed listen engages itself),
    the rest the bulk. What a peer that had nothing new for us at `since`, and
    still holds the same, was never asked about (sync_walk's note,
    BACKGROUND-COST-1 R2). `lyrics` as gap_tracks_sql's."""
    lyric = f" OR NOT {HOLDS_LYRICS.format(t='ta.track_id')}" if lyrics else ""
    return db_query(
        conn,
        f"""WITH gap AS MATERIALIZED (
                SELECT DISTINCT ta.track_id, ta.artist_id
                  FROM tracks t
                  JOIN track_artists ta ON ta.track_id = t.id
                 WHERE t.updated_at >= %(since)s
                   AND (NOT {_ANALYSED} OR NOT {_FEATURED} OR NOT {_INSTRUMENTED}{lyric})),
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
