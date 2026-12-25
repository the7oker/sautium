"""
P2P ListenBrainz statistics slices — the second dump family (2026-09-20).

A node holding the ListenBrainz statistics dump (backend/lb_dump_load.py)
answers a batch of ARTIST MBIDs with one signed blob each: the artist's own
totals plus every recording credited to it, straight from lb_recording /
lb_artist. The requester upserts the rows into the same two tables, and the
artist page / genre page rank by them exactly as a dump node would. Keyed by
MBID, not name: ListenBrainz speaks MBIDs, the requester already holds its
artists' MBIDs (canon, carry, seed), and namesakes cannot collide.

Separate from the MusicBrainz slices in every artefact — context prefix,
protocol version, ledgers, capabilities, route family — because a node may
hold either dump and one ledger cannot track two families' holes.

VERSIONED from the start (the MB family took the request over on 2026-12-25,
for the names an event has outrun alone): ``dump_version`` rides
inside the signed bytes and in every ledger row; a request carries
``min_version`` (the newest dump the requester learnt a source holds) and a
cached blob older than that is ``missing``, not an answer; a dump node never
serves a cache older than its own dump; the requester re-asks any artist
whose ledger row is older than the newest version seen — a signed
zero-match ("unknown to ListenBrainz at version X") included. Imports move
a row forward only, so slices of one recording credited to two artists may
arrive at different versions in any order.

Framework-agnostic like mb_slice_queries: functions take a psycopg2
connection; both peer surfaces (desktop/p2p/sync_server.py and
backend/routers/sync.py) import this module as-is.
"""

import base64
import gzip
import hashlib
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple
from uuid import UUID

from desktop.p2p.mb_slice_queries import BuildBudget, addr_uuid  # noqa: F401 — the one node_addr formula

logger = logging.getLogger(__name__)

# Mirrors backend/lb_dump_load.LB_LOAD_LOCK_KEY — the loader holds this
# advisory lock for its whole stage+aggregate+swap; a slice cut meanwhile
# would be signed from a half-built table and close an MBID for good.
LB_LOAD_LOCK_KEY = 0x6C626C64
DB_VERSION_KEY = "listenbrainz.db_version"

MAX_MBIDS_PER_REQUEST = 50
# The dump's per-user top-1000 lists leave a prolific artist with a few
# thousand credited recordings at most; the cap is a guard, `truncated`
# rides INSIDE the signed blob so the requester knows the slice is a head.
MAX_RECORDINGS_PER_SLICE = 5000
# Replicas keep blobs below this — LB blobs are tens of KB, so in practice
# everything; the cap is the mb_slice_blobs posture kept for symmetry.
RESERVE_BLOB_MAX_GZ = 2 * 1024 * 1024
# What one received blob may inflate to — MAX_RECORDINGS_PER_SLICE rows are
# well under a megabyte; the author's bytes are inflated before their
# signature can be checked.
BLOB_RAW_MAX = 16 * 1024 * 1024

# A dump node's builds, node-wide (mb_slice_queries.BuildBudget): a miss past
# the budget is `missing` for that answer. An MBID ListenBrainz does not know
# is answered signed and never kept — any well-formed UUID is one.
BUILD_CONCURRENCY = 2
BUILDS_PER_MINUTE = 300
_builds = BuildBudget(BUILD_CONCURRENCY, BUILDS_PER_MINUTE)

# Domain separation: a receipt can never be replayed as a chat/sync/birth
# or MB-slice signature. Widening the payload later means bumping this AND
# wiping every node's ledgers — a signed hole closes an MBID for good.
RECEIPT_CONTEXT = b"sautium-lb-slice-v1:"
# The format of the signed bytes — what every kept blob and every dump node's
# cache carries; it did not change with the protocol.
BLOB_FORMAT = 1
# v2 (2026-11-07): any dump holder may author slices — an entry carries its
# author's birth certificate (author_cert, and author_proof for `pow`) beside
# the v1 bytes, and a node passes a blob on only once its own check ran
# (desktop/p2p/slice_checks.py).
PROTOCOL_VERSION = 2


class DumpBusy(Exception):
    """A full dump load is in progress on the serving node — retry later."""


# A dump's version, as ListenBrainz names its statistics dumps
# (backend/lb_dump_load._ARCHIVE_RE): YYYYMMDD-HHMMSS.
_VERSION_RE = re.compile(r"^\d{8}-\d{6}$")


def plausible_version(value) -> bool:
    """A version in the dump's own format and no later than a day ahead — the
    bound while MetaBrainz's own listing has not been read yet
    (desktop/p2p/published.py): the newest version decides what every node
    asks again, and one that sorts after every real one would never be
    superseded."""
    if not isinstance(value, str) or not _VERSION_RE.match(value):
        return False
    try:
        stamp = datetime.strptime(value, "%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    return stamp <= datetime.now(timezone.utc) + timedelta(days=1)


def mbid_key(value) -> Optional[str]:
    """The canonical (lowercase, hyphenated) form of an MBID string, or None
    when it is not one — the requester's key, the blob's key, the ledger's key."""
    if not isinstance(value, str):
        return None
    try:
        return str(UUID(value.strip()))
    except (ValueError, AttributeError):
        return None


# ---------------------------------------------------------------------------
# Authorship receipt — per artist MBID
# ---------------------------------------------------------------------------

def slice_blob(artist_mbid: str, one: dict) -> bytes:
    """Canonical bytes of ONE artist's slice — what the dump node signs and
    every recipient hashes to verify. Rows are positional arrays sorted by
    recording MBID: Postgres row order never reaches the signature. Stored
    VERBATIM (gzipped) by recipients — re-serving hands back these exact
    bytes."""
    core = {
        "v": BLOB_FORMAT,
        "artist_mbid": mbid_key(artist_mbid),
        "dump_version": one["dump_version"],
        "artist": one.get("artist"),
        "recordings": sorted(one.get("recordings") or []),
        "truncated": bool(one.get("truncated")),
    }
    return json.dumps(core, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def receipt_message_for(blob: bytes) -> bytes:
    """The exact bytes the dump node signs / every recipient verifies."""
    return RECEIPT_CONTEXT + hashlib.sha256(blob).digest()


# ---------------------------------------------------------------------------
# Capability (is THIS node a dump holder?)
# ---------------------------------------------------------------------------

def local_dump_available(conn) -> Optional[str]:
    """Dump version string if a FULL load finished on this DSN (the one
    marker the loader writes) and the table still holds rows, else None. A
    slice node's lb_recording has rows too — its artists' slices — and no
    marker, so it never advertises a dump."""
    with conn.cursor() as cur:
        cur.execute("SELECT value FROM user_settings WHERE key = %s", (DB_VERSION_KEY,))
        row = cur.fetchone()
        version = row[0] if row else None
        if not version:
            return None
        cur.execute("SELECT EXISTS (SELECT 1 FROM lb_recording)")
        if not cur.fetchone()[0]:
            return None
    return str(version)


# ---------------------------------------------------------------------------
# Serving side
# ---------------------------------------------------------------------------

def get_slice_one(conn, artist_mbid: str, version: str) -> dict:
    """One artist's totals + credited recordings from the local dump. Raises
    DumpBusy while the loader holds its lock."""
    with conn.cursor() as cur:
        # Shared: builds side by side are no conflict; the loader's exclusive
        # hold still keeps every build out while it swaps the tables.
        cur.execute("SELECT pg_try_advisory_lock_shared(%s)", (LB_LOAD_LOCK_KEY,))
        if not cur.fetchone()[0]:
            raise DumpBusy()
        try:
            cur.execute("""
                SELECT recording_mbid::text, listen_count, user_count, artist_mbids::text[]
                  FROM lb_recording
                 WHERE artist_mbids @> ARRAY[%s::uuid]
                 ORDER BY listen_count DESC, recording_mbid
                 LIMIT %s""", (artist_mbid, MAX_RECORDINGS_PER_SLICE + 1))
            rows = cur.fetchall()
            cur.execute("SELECT listen_count, user_count FROM lb_artist WHERE artist_mbid = %s",
                        (artist_mbid,))
            artist = cur.fetchone()
        finally:
            cur.execute("SELECT pg_advisory_unlock_shared(%s)", (LB_LOAD_LOCK_KEY,))
    truncated = len(rows) > MAX_RECORDINGS_PER_SLICE
    return {
        "dump_version": version,
        "artist": [int(artist[0]), int(artist[1])] if artist else None,
        "recordings": [[r[0], int(r[1]), int(r[2]), sorted(x.lower() for x in (r[3] or []))]
                       for r in rows[:MAX_RECORDINGS_PER_SLICE]],
        "truncated": truncated,
    }


# ---------------------------------------------------------------------------
# Blob cache + replication (one table, three roles — see mb_slice_blobs)
# ---------------------------------------------------------------------------

# Whether a blob this node fetched for the artist MBID {mbid} (an SQL
# expression) serves this node only — the origin it had when fetched
# (2026-11-14). LB is asked for an opened page, an owned artist and an
# engaged one: it re-serves only what another node may already know of this
# node — an artist owned here or at the HQPlayer, or listened to to the end on
# this node; an opened page's artist, and one engaged only by imported
# Last.fm listens, stay here. Read at the import and by the one-time marking
# of the blobs kept before (db_migrate `slice_origins_v1`).
LOCAL_ONLY_SQL = """NOT EXISTS (
    SELECT 1 FROM artist_mbids lo_am
      JOIN track_artists lo_ta ON lo_ta.artist_id = lo_am.artist_id
     WHERE lo_am.mbid = {mbid}
       AND (EXISTS (SELECT 1 FROM owned_files lo_f WHERE lo_f.track_id = lo_ta.track_id)
            OR EXISTS (SELECT 1 FROM listening_history lo_lh
                        WHERE lo_lh.track_id = lo_ta.track_id AND lo_lh.source = 'sautium'
                          AND lo_lh.completed AND NOT lo_lh.skipped)))"""


def cached_slice(conn, mbid: str) -> Optional[dict]:
    with conn.cursor() as cur:
        cur.execute("SELECT dump_version, author_pubkey, sig, blob_gz, local_only"
                    "  FROM lb_slice_blobs WHERE artist_mbid = %s", (mbid,))
        row = cur.fetchone()
    if not row:
        return None
    return {"dump_version": row[0], "author_pubkey": row[1].strip(),
            "sig": row[2].strip(), "blob_gz": bytes(row[3]), "local_only": row[4]}


def store_slice_blob(conn, mbid: str, dump_version: str, author_pubkey: str,
                     sig: str, blob_gz: bytes, cap: bool = True,
                     relay: Optional[str] = None, local: bool = False) -> bool:
    """Upsert one verified blob, forward only by dump version. `cap=True` is
    the replica posture (skip oversized); `local` keeps it for this node
    alone (LOCAL_ONLY_SQL); a dump node stores its own regardless — that is
    the cache, `relay` None. Another blob in its place is checked anew before
    it passes on, its pending check's draw gone; the same bytes again keep
    their verdict."""
    if cap and len(blob_gz) > RESERVE_BLOB_MAX_GZ:
        return False
    # A dump node's own build (cap False) is dated to the day: the moment of
    # a first ask is no record it keeps. A replica's blob keeps its arrival.
    created = "date_trunc('day', now())" if not cap else "now()"
    with conn.cursor() as cur:
        cur.execute("""DELETE FROM slice_check_plans p
                        WHERE p.family = 'lb' AND p.key = %s
                          AND NOT EXISTS (SELECT 1 FROM lb_slice_blobs b
                                           WHERE b.artist_mbid = %s AND b.blob_gz = %s)""",
                    (mbid, mbid, blob_gz))
        cur.execute(f"""
            INSERT INTO lb_slice_blobs
                   (artist_mbid, dump_version, author_pubkey, sig, blob_gz, relay, local_only,
                    created_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, {created})
            ON CONFLICT (artist_mbid) DO UPDATE SET
                dump_version = EXCLUDED.dump_version,
                author_pubkey = EXCLUDED.author_pubkey,
                sig = EXCLUDED.sig,
                blob_gz = EXCLUDED.blob_gz,
                relay = EXCLUDED.relay,
                local_only = EXCLUDED.local_only,
                checked_at = CASE WHEN lb_slice_blobs.blob_gz = EXCLUDED.blob_gz
                                  THEN lb_slice_blobs.checked_at END,
                suspect = lb_slice_blobs.blob_gz = EXCLUDED.blob_gz AND lb_slice_blobs.suspect,
                created_at = CASE WHEN lb_slice_blobs.blob_gz = EXCLUDED.blob_gz
                                  THEN lb_slice_blobs.created_at ELSE EXCLUDED.created_at END
            WHERE EXCLUDED.dump_version >= lb_slice_blobs.dump_version""",
            (mbid, dump_version, author_pubkey, sig, blob_gz, relay, local))
    return True


def count_slice_blobs(conn, own_pubkey: Optional[str] = None) -> int:
    """What /health advertises: the blobs this node may pass on, checked or
    not yet (desktop/p2p/slice_checks.checkable_count)."""
    from desktop.p2p import slice_checks
    return slice_checks.checkable_count(conn, "lb", own_pubkey)


def max_blob_version(conn) -> Optional[str]:
    """The newest dump version this node's inventory carries — what a
    replica-only network still learns a "newest known" from — of the blobs
    it may pass on: one kept for this node alone is no inventory's."""
    with conn.cursor() as cur:
        cur.execute("SELECT max(dump_version) FROM lb_slice_blobs WHERE NOT local_only")
        row = cur.fetchone()
    return row[0] if row and row[0] else None


def serve_slices(conn, artist_mbids: list, min_version: Optional[str] = None,
                 sign_fn=None, author_pubkey: str = "",
                 requester: Optional[str] = "", own_cert: Optional[tuple] = None,
                 own_pubkey: Optional[str] = None) -> dict:
    """The shared v2 server body for both surfaces.

    Per MBID: a cached blob answers when it is at least ``min_version`` AND
    not older than this node's own dump (a dump node never re-serves a cache
    its loader has superseded), and — another author's — once this node
    checked it (desktop/p2p/slice_checks.servable; not checked lately, it is
    `missing` this time and its check queued); a dump node computes+signs+
    caches otherwise (`sign_fn` present, a local dump at least
    ``min_version``), within the build budget `requester` (its address) has a
    share of; everything else lands in `missing` — the requester takes misses
    to the next candidate. The entry carries the ORIGINAL author's pubkey,
    signature and certificate (`own_cert` for this node's own build)."""
    from desktop.p2p import slice_checks, slice_trust
    if not isinstance(artist_mbids, list) or not artist_mbids \
            or len(artist_mbids) > MAX_MBIDS_PER_REQUEST:
        raise ValueError(f"artist_mbids must be a list of 1..{MAX_MBIDS_PER_REQUEST}")
    keys = [mbid_key(m) for m in artist_mbids]
    if any(k is None for k in keys):
        raise ValueError("artist_mbids must be UUID strings")
    if min_version is not None and not isinstance(min_version, str):
        raise ValueError("min_version must be a string")

    local = local_dump_available(conn)
    can_build = (sign_fn is not None and local is not None
                 and (min_version is None or local >= min_version))
    own = (own_pubkey or author_pubkey or "").lower() or None
    slices, missing = {}, []
    for asked, key in zip(artist_mbids, keys):
        entry = cached_slice(conn, key)
        if entry is not None and (entry["local_only"]
                                  or (min_version is not None and entry["dump_version"] < min_version)
                                  or (local is not None and entry["dump_version"] < local)):
            # A blob fetched for this node's own (an opened page, an artist of
            # the imported history alone) is no other node's to learn of.
            entry = None
        cert = None
        if entry is not None and entry["author_pubkey"].lower() == own:
            cert = own_cert
        elif entry is not None:
            ok = slice_checks.servable(conn, "lb", key, own)
            if ok is None:
                slice_checks.request_check(conn, "lb", key)
            cert = slice_trust.author_certificate(conn, entry["author_pubkey"]) if ok else None
            if not cert:
                entry = None
        if entry is None and can_build and _builds.admit(requester):
            one = None
            try:
                one = get_slice_one(conn, key, local)          # may raise DumpBusy
            finally:
                _builds.done(requester, counted=bool(one and (one["artist"] or one["recordings"])))
            blob = slice_blob(key, one)
            sig = sign_fn(receipt_message_for(blob)).hex()
            blob_gz = gzip.compress(blob)
            if one["artist"] or one["recordings"]:
                store_slice_blob(conn, key, local, author_pubkey, sig, blob_gz, cap=False)
            entry = {"dump_version": local, "author_pubkey": author_pubkey,
                     "sig": sig, "blob_gz": blob_gz}
            cert = own_cert
        if entry is None or not cert:
            missing.append(asked)
            continue
        slices[asked] = {
            "dump_version": entry["dump_version"],
            "author_pubkey": entry["author_pubkey"],
            "sig": entry["sig"],
            "blob_gz": base64.b64encode(entry["blob_gz"]).decode("ascii"),
            "author_cert": cert[0],
            "author_proof": cert[1],
        }
    return {"v": PROTOCOL_VERSION, "slices": slices, "missing": missing}


# ---------------------------------------------------------------------------
# Requester side
# ---------------------------------------------------------------------------

def verify_slice_entry(artist_mbid: str, entry: dict,
                       min_version: Optional[str] = None,
                       published: Optional[str] = None) -> Optional[Tuple[dict, bytes, dict, Optional[dict]]]:
    """Full per-artist verification on the receiving side: the author's birth
    certificate is the authority's and names the author (a `pow` one with its
    proof bound to it) → gunzip → hash → author signature → the blob's own
    version (its format, and no later than the newest MetaBrainz published —
    `published`, or a day ahead before the listing was read), artist and
    protocol match what was asked. Returns (core, blob_gz, certificate,
    proof) or None. Every hop runs exactly this, against the ORIGINAL
    author's key. Anything malformed on the wire is a rejection, never an
    exception — the peer is untrusted."""
    from desktop.node_identity import verify_signature
    from desktop.p2p import slice_trust, wire
    try:
        author = entry.get("author_pubkey")
        if not isinstance(author, str) or len(author) != 64:
            return None
        certified = slice_trust.entry_certificate(entry, author)
        if certified is None:
            return None
        blob_gz = base64.b64decode(entry.get("blob_gz") or "")
        blob = wire.gunzip(blob_gz, BLOB_RAW_MAX)
        sig = entry.get("sig") or ""
        if not verify_signature(receipt_message_for(blob), bytes.fromhex(sig), author):
            return None
        core = wire.loads(blob)
        if not isinstance(core, dict) or core.get("v") != BLOB_FORMAT:
            return None
        if core.get("artist_mbid") != mbid_key(artist_mbid):
            return None
        version = core.get("dump_version")
        if not plausible_version(version) or (published is not None and version > published):
            return None
        if min_version is not None and version < min_version:
            return None
        return core, blob_gz, certified[0], certified[1]
    except (ValueError, TypeError, KeyError, OSError, EOFError):
        return None


def pending_slice_mbids(conn, limit: int = 200,
                        newest_version: Optional[str] = None) -> List[Tuple[str, Optional[str], bool]]:
    """(artist MBID, ledger version | None, an opened page's) the cycle
    should ask for, up to `limit`: every MBID of an artist page opened (the
    on-demand lane — lb_slice_requests, which the page waits on), then a
    random draw from the OWNED artists (an owned file, here or at the
    HQPlayer: owned_files) and
    the ENGAGED ones (a completed, unskipped listen — the rule that gates
    every per-artist fan-out). One pool and no order inside it: a request
    does not tell an owned artist from a listened one (the mixed stream,
    2026-11-14; until then the tiers went in order, the owned first).
    Phantom artists nobody opened are never asked in bulk.

    A ledger row closes an MBID only at its version: with a newer version
    reachable (``newest_version``) every older row — a signed zero-match
    included — is asked again."""
    with conn.cursor() as cur:
        cur.execute("""
            WITH cand AS (
                SELECT am.mbid, TRUE AS opened
                  FROM lb_slice_requests r
                  JOIN artist_mbids am ON am.artist_id = r.artist_id
                UNION ALL
                SELECT am.mbid, FALSE
                  FROM artist_mbids am
                 WHERE EXISTS (SELECT 1 FROM track_artists ta
                               JOIN owned_files f ON f.track_id = ta.track_id
                               WHERE ta.artist_id = am.artist_id)
                UNION ALL
                SELECT am.mbid, FALSE
                  FROM artist_mbids am
                 WHERE EXISTS (SELECT 1 FROM track_artists ta
                               JOIN listening_history lh ON lh.track_id = ta.track_id
                               WHERE ta.artist_id = am.artist_id
                                 AND lh.completed AND NOT lh.skipped)
            )
            SELECT c.mbid::text, f.dump_version, bool_or(c.opened)
              FROM cand c
              LEFT JOIN lb_slice_fetches f ON f.artist_mbid = c.mbid
             WHERE f.artist_mbid IS NULL
                OR (%(newest)s IS NOT NULL AND f.dump_version < %(newest)s)
             GROUP BY c.mbid, f.dump_version
             ORDER BY bool_or(c.opened) DESC, random()
             LIMIT %(lim)s
        """, {"newest": newest_version, "lim": limit})
        return [(r[0], r[1], r[2]) for r in cur.fetchall()]


def _count(value, bound: int = 2 ** 31) -> bool:
    """A count its column holds (lb_recording / lb_artist: listens BIGINT,
    listeners INTEGER)."""
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value < bound


def _row_of(row, mbid: str) -> bool:
    """[recording mbid, listens, listeners, credited artist mbids] crediting
    `mbid` — every MBID of it one, so nothing of it reaches a cast that would
    raise."""
    return (isinstance(row, list) and len(row) == 4 and mbid_key(row[0]) is not None
            and _count(row[1], 2 ** 63) and _count(row[2]) and isinstance(row[3], list)
            and all(mbid_key(x) is not None for x in row[3])
            and mbid in {mbid_key(x) for x in row[3]})


def import_slice(conn, artist_mbid: str, core: dict, blob_gz: bytes, entry: dict,
                 source_node: str, source_addr: Optional[str],
                 relay: Optional[str] = None) -> int:
    """A verified slice into the local tables, in the caller's transaction:
    the rows (forward-only by dump version — a recording credited to two
    artists arrives from two slices, in any order), the ledger row, the
    subject index, the re-serve blob, and the on-demand request it answers.
    `relay` is the key the source's TLS channel proved. Returns the number of
    recordings carried."""
    from desktop.p2p import slice_trust
    from psycopg2.extras import execute_values
    mbid = mbid_key(artist_mbid)
    version = core["dump_version"]
    # A row counts only in its shape and for the artist it was asked for: the
    # slice's word on one artist never sets another's numbers.
    recordings = [r for r in core.get("recordings") or [] if _row_of(r, mbid)]
    with conn.cursor() as cur:
        if recordings:
            execute_values(cur, """
                INSERT INTO lb_recording
                       (recording_mbid, listen_count, user_count, artist_mbids, dump_version)
                VALUES %s
                ON CONFLICT (recording_mbid) DO UPDATE SET
                    listen_count = EXCLUDED.listen_count,
                    user_count   = EXCLUDED.user_count,
                    artist_mbids = EXCLUDED.artist_mbids,
                    dump_version = EXCLUDED.dump_version
                WHERE EXCLUDED.dump_version >= lb_recording.dump_version""",
                [(mbid_key(r[0]), r[1], r[2], [mbid_key(x) for x in r[3]], version)
                 for r in recordings],
                template="(%s::uuid, %s, %s, %s::uuid[], %s)", page_size=500)
        artist = core.get("artist")
        if not (isinstance(artist, list) and len(artist) == 2
                and _count(artist[0], 2 ** 63) and _count(artist[1])):
            artist = None
        if artist:
            cur.execute("""
                INSERT INTO lb_artist (artist_mbid, listen_count, user_count, dump_version)
                VALUES (%s::uuid, %s, %s, %s)
                ON CONFLICT (artist_mbid) DO UPDATE SET
                    listen_count = EXCLUDED.listen_count,
                    user_count   = EXCLUDED.user_count,
                    dump_version = EXCLUDED.dump_version
                WHERE EXCLUDED.dump_version >= lb_artist.dump_version""",
                (mbid, int(artist[0]), int(artist[1]), version))
        author = (entry.get("author_pubkey") or "").lower()
        relay = (relay or author).lower()
        payload = hashlib.sha256(blob_gz).hexdigest()
        # Its origin as it is now, at the fetch, before the on-demand request
        # it answers goes.
        cur.execute("SELECT " + LOCAL_ONLY_SQL.format(mbid="%s::uuid"), (mbid,))
        local = bool(cur.fetchone()[0])
        cur.execute("""
            INSERT INTO lb_slice_fetches
                   (artist_mbid, dump_version, recordings, source_node, source_pubkey,
                    receipt, payload_sha256, source_addr, relay)
            VALUES (%s::uuid, %s, %s, %s, %s, %s, %s, %s::uuid, %s)
            ON CONFLICT (artist_mbid) DO UPDATE SET
                dump_version   = EXCLUDED.dump_version,
                recordings     = EXCLUDED.recordings,
                source_node    = EXCLUDED.source_node,
                source_pubkey  = EXCLUDED.source_pubkey,
                receipt        = EXCLUDED.receipt,
                payload_sha256 = EXCLUDED.payload_sha256,
                source_addr    = EXCLUDED.source_addr,
                relay          = EXCLUDED.relay,
                fetched_at     = now()
            WHERE EXCLUDED.dump_version >= lb_slice_fetches.dump_version""",
            (mbid, version, len(recordings), source_node, author,
             entry.get("sig"), payload, source_addr, relay))
        cur.execute("""
            DELETE FROM lb_slice_requests r
             USING artist_mbids am
             WHERE am.artist_id = r.artist_id AND am.mbid = %s::uuid""", (mbid,))
    slice_trust.index(conn, "lb", mbid, author, relay, source_addr, payload, version, [mbid], [])
    store_slice_blob(conn, mbid, version, author, entry.get("sig") or "", blob_gz, cap=True,
                     relay=relay, local=local)
    return len(recordings)
