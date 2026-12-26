"""Download + aggregate the ListenBrainz statistics dump into the local
``lb_recording`` / ``lb_artist`` tables — the listening-statistics layer that
replaced Last.fm's per-track counts on 2026-09-20 (Last.fm's terms kept those
node-local; ListenBrainz data is CC0, so this layer travels between nodes as
signed per-artist slices, desktop/p2p/lb_slice_queries.py).

What the dump is: ``listenbrainz-statistics-dump-<ts>.tar.zst`` (~25 GB) under
``fullexport/listenbrainz-dump-<id>-<ts>-full/``, twice a month. Inside,
``lbdump/statistics/{stat}_{range}.jsonl`` — one JSON document per LB USER
and stat, its ``data`` array being that user's TOP 1000 recordings / artists.
Per-recording totals are NOT in any public dump (ListenBrainz keeps its
``popularity`` tables to itself), so this loader derives them: SUM of the
users' listen counts and COUNT of users, over ``recordings_all_time.jsonl``
and ``artists_all_time.jsonl`` only. Both are LOWER BOUNDS of the true
totals — a listen outside a user's top 1000 never reaches the dump — and
every consumer treats them as a rank, never as a figure to quote.

ECONOMICAL path, like mb_dump_load: the archive is streamed once through
``zstandard`` + ``tarfile`` and the items of the two members are COPYed
into UNLOGGED staging tables; the two aggregates are one ``GROUP BY`` each
(pushed into SQL, never a Python dict — 20 M+ distinct recordings). The tar
delivers artists first and recordings second, so reading stops after
``recordings_all_time.jsonl`` and the rest of the archive is never
decompressed. The new tables are built beside the old ones and SWAPPED in one
short transaction: readers are never blocked for the minutes the aggregation
takes and never see an empty table.

ONE completion marker: ``user_settings['listenbrainz.db_version']``, the only
value ever signed into a slice and the only "loaded here" truth (the MB
loader's file + key pair is what let its signed version and its serve gate
disagree). The archive name carries the version for download resume.

A load the end of its process cuts is finished at the next start where its
archive is on the disk, as the MusicBrainz one is (dump_job.finish_cut): its working tables go (mend), and it
runs again from the archive, which stays on the disk until it is done, or is no
good (dump_common.refusing). A person's Cancel cuts it the same way
(dump_common.Cancelled), and it is finished when they ask for it. Its
record (LOADING_KEY) says nothing of the tables in use, which stood whole all
the while.
"""

import argparse
import json
import logging
import os
import re
import tarfile
import time
from contextlib import nullcontext
from typing import Dict, Optional, Tuple

import dump_common
from desktop import db_init, dump_sizes, tls_trust
from dump_common import (NO_HOLD, BadArchive, Hold, ProgressCb, ProgressReader, answered, change_place, copy_rows,
                         discard_other_versions, download_resumable, empty_tables, ending, load_lock, noop as _noop,
                         reading, rebuild_indexes, record_load, refusing, silent, standing, table_stats, unlock_all,
                         verified)

logger = logging.getLogger("lb_dump_load")

_HERE = os.path.dirname(os.path.abspath(__file__))
_DATA = os.environ.get("LB_DUMP_DIR") or os.path.normpath(os.path.join(_HERE, "..", "data", "lbdump"))

# Runtime disk gate (agent quote + update precondition). Measured on the
# master, 2026-09-20, dump 20260915-000002: staging 5.0 GB (29.6 M artist
# rows + 39.1 M recording rows from 84 850 users). The archive, the
# staging tables and BOTH generations of the tables coexist at peak (the
# swap keeps the old ones until the new ones are indexed), on one disk or on
# two (disk_budget). Wall time: 17 min download at ~24 MB/s, 3 min
# checksum, 7 min stage + aggregate + swap.
SIZES = dump_sizes.LISTENBRAINZ

from desktop.p2p.published import LB_FULLEXPORT as _FULLEXPORT, USER_AGENT as _LB_UA  # noqa: E402
from desktop.p2p.published import parse_directory, parse_listing  # noqa: E402,F401 — one parser

_HEADERS = {"User-Agent": _LB_UA}
_HEX64 = re.compile(r"[0-9a-fA-F]{64}")
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

# tar member basename → staging table. The dump tool writes stats in the
# order artists, recordings, releases, daily_activity, listening_activity,
# each over every range with all_time last — so these two close the useful
# part of the stream.
_MEMBERS = {"artists_all_time.jsonl": "lb_stage_artist",
            "recordings_all_time.jsonl": "lb_stage_recording"}
_LAST_MEMBER = "recordings_all_time.jsonl"

TABLES = ("lb_recording", "lb_artist")
_LEDGERS = ("lb_slice_fetches", "lb_slice_blobs", "lb_slice_requests")

# Cross-process "reload in flight" signal, held for the whole stage+aggregate
# +swap: the slice server try-locks it and answers 503 while held (a slice
# cut from a half-built table would be signed and closed for good on the
# requester), slice imports queue behind it. Never MB's 0x6D626C64.
LB_LOAD_LOCK_KEY = 0x6C626C64  # "lbld"
# Documents (one LB user's top list each, up to 1000 items) a staging COPY
# takes: the stage's item boundary, where the music is waited for between
# two statements instead of after the whole member.
STAGE_BATCH_DOCS = 5000
DB_VERSION_KEY = "listenbrainz.db_version"
# A load begun and not ended: {"version", "sha256" of its archive, "held", what
# the tables took as it began}. A restore takes it away (node_backup.DUMP_LOADING)
LOADING_KEY = "listenbrainz.load_under_way"
# The version whose archive was no good (dump_common.refusing), until a load
# ends well. A restore takes it away too (node_backup.DUMP_REFUSED). The
# account's own refusal is `listenbrainz.refused` (listenbrainz_auth)
REFUSED_KEY = "listenbrainz.dump_refused"


# What a load fills before its tables take the old ones' places (_stage, _aggregate)
_WORKING = ("lb_stage_recording", "lb_stage_artist", "lb_recording_new", "lb_artist_new")
_ARCHIVES = "*.tar.zst"


def _archive_path(version: str) -> str:
    return os.path.join(_DATA, f"listenbrainz-statistics-dump-{version}.tar.zst")


_ANY_VERSION = re.compile(r"listenbrainz-statistics-dump-.+\.tar\.zst")


# ── version ──────────────────────────────────────────────────────────────────

def latest_version() -> Optional[Tuple[str, str]]:
    """(dump_version, archive url) of the newest complete statistics dump, or
    None if the mirror does not answer (`silent`); an answer without one
    raises. The version is the archive's own timestamp — the one that ends up
    in the DB marker and in every slice.
    Retried like the MB check: the mirror intermittently drops the TLS
    handshake, and one blip shouldn't fail the whole update."""
    import httpx
    for attempt in range(3):
        try:
            with httpx.Client(headers=_HEADERS, follow_redirects=True,
                              timeout=httpx.Timeout(30.0, connect=30.0),
                              verify=tls_trust.context()) as c:
                r = c.get(f"{_FULLEXPORT}/")
                r.raise_for_status()
                dirs = parse_listing(r.text)
                if not dirs:
                    raise RuntimeError("no full exports in the ListenBrainz listing")
                for _, d in dirs[:3]:
                    r = c.get(f"{_FULLEXPORT}/{d}/")
                    r.raise_for_status()
                    found = parse_directory(r.text)
                    if found:
                        version, archive = found
                        return version, f"{_FULLEXPORT}/{d}/{archive}"
                raise RuntimeError("no complete statistics dump in the newest ListenBrainz exports")
        except Exception as e:
            if not silent(e):
                raise
            logger.warning("LB latest-version check failed (try %d/3): %s", attempt + 1, e)
            if attempt < 2:
                time.sleep(2)
    return None


def loaded_version() -> Optional[str]:
    """The dump version a FULL load finished on THIS database, else None."""
    from db_pool import db_query_one
    row = db_query_one("SELECT value FROM user_settings WHERE key = %(k)s", {"k": DB_VERSION_KEY})
    if not row or row["value"] in (None, ""):
        return None
    return str(row["value"])


# ── download + verify ────────────────────────────────────────────────────────

def expected_sha256(url: str) -> str:
    """The mirror's SHA-256 for the archive at ``url``. Fail closed: no
    checksum, no load — a mirror blip here costs a retry, a silently
    truncated 25 GB archive would cost a corrupt statistics layer."""
    import httpx
    r = httpx.get(url + ".sha256", headers=_HEADERS, timeout=30.0, follow_redirects=True,
                  verify=tls_trust.context())
    r.raise_for_status()
    tokens = r.text.split()
    if not tokens or not _HEX64.fullmatch(tokens[0]):
        raise RuntimeError(f"unparsable checksum file for {os.path.basename(url)}")
    return tokens[0].lower()


def download(version: str, url: str, expected: str, progress_cb: ProgressCb = _noop,
             hold: Hold = NO_HOLD) -> str:
    """Resumable download of the statistics archive, verified against
    ``expected``, the mirror's .sha256, before anything reads it."""
    path = _archive_path(version)
    discard_other_versions(_DATA, _ANY_VERSION, path)
    resumed = os.path.exists(path)      # begun before this, it may have been spoiled here, not by the mirror
    download_resumable(url, path, progress_cb, label="ListenBrainz statistics",
                       headers=_HEADERS, hold=hold)
    with nullcontext() if resumed else refusing(REFUSED_KEY, version, path):
        return verified(path, expected, progress_cb, hold)


# ── the JSONL → COPY reader ──────────────────────────────────────────────────

def recording_row(item: dict) -> Optional[bytes]:
    """One COPY text line for a user's recording item, or None for an
    unmapped listen (no recording MBID — the dump keeps those too)."""
    mbid = item.get("recording_mbid")
    if not isinstance(mbid, str) or not _UUID_RE.match(mbid):
        return None
    try:
        n = int(item.get("listen_count") or 0)
    except (TypeError, ValueError):
        return None
    if n <= 0:
        return None
    arts = item.get("artist_mbids") or []
    keep = [a.lower() for a in arts if isinstance(a, str) and _UUID_RE.match(a)]
    return f"{mbid.lower()}\t{n}\t{{{','.join(keep)}}}\n".encode()


def artist_row(item: dict) -> Optional[bytes]:
    mbid = item.get("artist_mbid")
    if not isinstance(mbid, str) or not _UUID_RE.match(mbid):
        return None
    try:
        n = int(item.get("listen_count") or 0)
    except (TypeError, ValueError):
        return None
    if n <= 0:
        return None
    return f"{mbid.lower()}\t{n}\n".encode()


_PARSERS = {"lb_stage_artist": artist_row, "lb_stage_recording": recording_row}


class ItemRows:
    """A COPY source over a statistics member: each JSONL line is one user's
    document, each of its ``data`` items becomes one staging row. A returned
    chunk always ends on a row boundary and may exceed ``size`` (one document
    is up to 1000 rows) — COPY accepts both, only an empty result ends it.
    The member is read in batches of ``batch`` documents, one COPY each: the
    end of a batch is the stage's item boundary, where the load gives way to
    the music between two statements. ``next_batch()`` opens the next one;
    ``ended`` says the member has no line left."""

    def __init__(self, fh, parse, batch: int = 0):
        self._fh, self._parse = fh, parse
        self._batch = batch
        self._in_batch = 0
        self.ended = False
        self.docs = 0
        self.seen = 0
        self.kept = 0

    def next_batch(self) -> None:
        self._in_batch = 0

    def read(self, size: int = -1) -> bytes:
        out: list = []
        got = 0
        while size < 0 or got < size:
            if self._batch and self._in_batch >= self._batch:
                break
            line = self._fh.readline()
            if not line:
                self.ended = True
                break
            self._in_batch += 1
            self.docs += 1
            doc = json.loads(line)
            for item in doc.get("data") or ():
                self.seen += 1
                row = self._parse(item)
                if row is None:
                    continue
                out.append(row)
                got += len(row)
                self.kept += 1
        return b"".join(out)


# ── streaming load ───────────────────────────────────────────────────────────

def _ensure_schema(cur) -> None:
    for table in TABLES + _LEDGERS:
        cur.execute("SELECT to_regclass(%s)", (table,))
        if cur.fetchone()[0] is None:
            raise RuntimeError(f"table {table} missing — apply the lb_* DDL (migration 020)")


def _stage(conn, path: str, progress_cb: ProgressCb, hold: Hold = NO_HOLD) -> Dict[str, int]:
    """Stream the archive once; COPY the two useful members into the staging
    tables, a batch of documents a statement (``hold`` asked between them);
    stop at the end of the recordings member."""
    import zstandard
    size = os.path.getsize(path)
    kept: Dict[str, int] = {}
    with conn.cursor() as cur:
        cur.execute("DROP TABLE IF EXISTS lb_stage_recording, lb_stage_artist")
        cur.execute("CREATE UNLOGGED TABLE lb_stage_recording ("
                    "recording_mbid uuid NOT NULL, listen_count bigint NOT NULL, "
                    "artist_mbids uuid[] NOT NULL)")
        cur.execute("CREATE UNLOGGED TABLE lb_stage_artist ("
                    "artist_mbid uuid NOT NULL, listen_count bigint NOT NULL)")

    def _on_bytes(n: int) -> None:
        hold.cancelled()                # the members between the two are read through as well
        # Compressed bytes consumed — honest, the bar simply stops where the
        # useful members end and the phase flips to aggregating.
        progress_cb({"phase": "loading", "pct": min(99, round(n / size * 100)) if size else 0})

    with open(path, "rb") as raw, reading(path, zstandard.ZstdError):
        reader = ProgressReader(raw, _on_bytes)
        with zstandard.ZstdDecompressor().stream_reader(reader, read_across_frames=True) as z:
            with tarfile.open(fileobj=z, mode="r|") as tar:
                for member in tar:
                    name = os.path.basename(member.name)
                    table = _MEMBERS.get(name)
                    if table is None:
                        continue
                    fh = tar.extractfile(member)
                    if fh is None:
                        continue
                    rows = ItemRows(fh, _PARSERS[table], STAGE_BATCH_DOCS)
                    t0 = time.monotonic()
                    while not rows.ended:
                        hold()
                        with conn.cursor() as cur:
                            copy_rows(cur, f"COPY {table} FROM STDIN", rows, path)
                        rows.next_batch()
                    kept[name] = rows.kept
                    logger.info("%s: %d users, %d of %d items kept in %.0fs", name,
                                rows.docs, rows.kept, rows.seen, time.monotonic() - t0)
                    if name == _LAST_MEMBER:
                        break
    missing = [m for m in _MEMBERS if m not in kept]
    if missing:
        raise BadArchive(f"archive lacks {missing}")
    return kept


def _key(table: str, column: str) -> str:
    """The key of a new table as live_index_ddl has one: its index, then the
    constraint on it. The column is NOT NULL as the old table's is (LIKE)."""
    return (f"CREATE UNIQUE INDEX {table}_pkey ON {table} USING btree ({column}); "
            f"ALTER TABLE {table} ADD CONSTRAINT {table}_pkey PRIMARY KEY USING INDEX {table}_pkey")


def _aggregate(conn, version: str, progress_cb: ProgressCb, hold: Hold = NO_HOLD) -> None:
    """Two GROUP BYs into fresh tables, each its own transaction (``hold``
    asked before each, and before each index build), indexed, then swapped
    in for the old ones in one short transaction. A DROP is no part of a
    GROUP BY's: it would keep who asks what the dropped table takes waiting
    to its commit. ``min(artist_mbids)``: the
    credit array is a property of the recording's MBID mapping, identical in
    every user's document — any one of them is the one. The fresh tables are
    no reader's until the swap, so a pause between them shows nobody half, and
    until it commits a Cancel leaves the old ones as they are."""
    progress_cb({"phase": "aggregating"})
    hold()
    with conn.cursor() as cur:
        cur.execute("DROP TABLE IF EXISTS lb_recording_new, lb_artist_new")
        cur.execute("BEGIN")
        cur.execute("SET LOCAL work_mem = '1GB'")
        cur.execute("CREATE TABLE lb_recording_new "
                    "(LIKE lb_recording INCLUDING DEFAULTS INCLUDING CONSTRAINTS)")
        cur.execute("""
            INSERT INTO lb_recording_new
                   (recording_mbid, listen_count, user_count, artist_mbids, dump_version)
            SELECT recording_mbid, SUM(listen_count), COUNT(*)::int, MIN(artist_mbids), %s
              FROM lb_stage_recording
             GROUP BY recording_mbid""", (version,))
        cur.execute("COMMIT")
    hold()
    with conn.cursor() as cur:
        cur.execute("BEGIN")
        cur.execute("SET LOCAL work_mem = '1GB'")
        cur.execute("CREATE TABLE lb_artist_new "
                    "(LIKE lb_artist INCLUDING DEFAULTS INCLUDING CONSTRAINTS)")
        cur.execute("""
            INSERT INTO lb_artist_new (artist_mbid, listen_count, user_count, dump_version)
            SELECT artist_mbid, SUM(listen_count), COUNT(*)::int, %s
              FROM lb_stage_artist
             GROUP BY artist_mbid""", (version,))
        cur.execute("COMMIT")
        cur.execute("DROP TABLE lb_stage_recording, lb_stage_artist")

    rebuild_indexes(conn, {
        "lb_recording_new_pkey": _key("lb_recording_new", "recording_mbid"),
        "idx_lb_recording_artists_new": "CREATE INDEX idx_lb_recording_artists_new "
                                        "ON lb_recording_new USING gin (artist_mbids)",
        "lb_artist_new_pkey": _key("lb_artist_new", "artist_mbid"),
    }, lambda f: progress_cb({"phase": "indexing", "pct": min(99, round(f * 100))}), hold)

    with change_place(conn, progress_cb) as cur:
        cur.execute("DROP TABLE lb_recording")
        cur.execute("ALTER TABLE lb_recording_new RENAME TO lb_recording")
        cur.execute("ALTER INDEX lb_recording_new_pkey RENAME TO lb_recording_pkey")
        cur.execute("ALTER INDEX idx_lb_recording_artists_new RENAME TO idx_lb_recording_artists")
        cur.execute("DROP TABLE lb_artist")
        cur.execute("ALTER TABLE lb_artist_new RENAME TO lb_artist")
        cur.execute("ALTER INDEX lb_artist_new_pkey RENAME TO lb_artist_pkey")
        # The dropped tables took the assistant's grants with them.
        db_init.grant_assistant_reads(cur)
        hold.finishing()


def stream_load(version: str, progress_cb: ProgressCb = _noop,
                hold: Hold = NO_HOLD, locked: bool = False) -> Dict[str, int]:
    """Stage + aggregate + swap under the loader's advisory lock (``locked``:
    the caller has it, a whole load's load_lock); ANALYZE after. ``hold`` is
    asked between statements, under the lock: the slice server answers 503
    while it is held, as for the whole load. Returns the kept-item counts per
    member."""
    from db_pool import get_conn
    path = _archive_path(version)
    if not os.path.exists(path):
        raise RuntimeError(f"dump not found: {path}")
    t0 = time.monotonic()
    with get_conn() as conn:
        with conn.cursor() as cur:
            _ensure_schema(cur)
        try:
            # Session-level lock on a POOLED connection — released explicitly
            # (unlock_all in the finally), never on connection close.
            if not locked:
                with hold.ended_by(ending(conn)), conn.cursor() as cur:
                    cur.execute("SELECT pg_advisory_lock(%s)", (LB_LOAD_LOCK_KEY,))
            with hold.ended_by(ending(conn)):
                kept = _stage(conn, path, progress_cb, hold)
                _aggregate(conn, version, progress_cb, hold)
        finally:
            unlock_all(conn)
        progress_cb({"phase": "analyzing"})
        with conn.cursor() as cur:
            for i, t in enumerate(TABLES):
                hold()
                progress_cb({"phase": "analyzing", "table": t,
                             "pct": round(i / len(TABLES) * 100)})
                cur.execute(f"ANALYZE {t}")
    logger.info("stream_load %s done in %.0fs", version, time.monotonic() - t0)
    return kept


# ── orchestrator ─────────────────────────────────────────────────────────────

def load_cut() -> Optional[Dict]:
    """The load this node began and has not ended (LOADING_KEY). A cut one
    where no load runs."""
    from db_pool import db_query_one
    row = db_query_one("SELECT value FROM user_settings WHERE key = %(k)s", {"k": LOADING_KEY})
    return row["value"] if row else None


def cut_on_disk() -> Optional[Dict]:
    """load_cut, where its archive is on the disk: it is finished with no
    network asked."""
    cut = load_cut()
    return cut if cut and os.path.exists(_archive_path(cut["version"])) else None


def cut_short() -> bool:
    """Whether a load was cut by the end of its process. Its working tables
    say it too — of one cut before the record was kept."""
    return load_cut() is not None or to_mend()


def to_mend() -> bool:
    """Whether a load left the database something to put right (mend): one
    that was cut, or that failed in a process that lives on."""
    return bool(standing(_WORKING))


def mend(progress_cb: ProgressCb = _noop) -> None:
    """The working tables of a load that was cut go; the tables in use it
    never touched."""
    dump_common.drop_working(LB_LOAD_LOCK_KEY, _WORKING)


def _mark_loaded(version: str, progress_cb: ProgressCb = _noop) -> None:
    """One transaction: the completion marker, the load's record gone, and the
    slice ledgers cleared — a node that holds the whole dump has nothing to ask
    for, and its cached blobs are at an old version (rebuilt lazily by the
    slice server)."""
    from db_pool import get_conn
    with get_conn() as conn:
        with change_place(conn, progress_cb) as cur:
            cur.execute("INSERT INTO user_settings (key, value) VALUES (%s, %s::jsonb) "
                        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                        (DB_VERSION_KEY, json.dumps(version)))
            cur.execute("DELETE FROM user_settings WHERE key = ANY(%s)", ([LOADING_KEY, REFUSED_KEY],))
            cur.execute("DELETE FROM lb_slice_fetches")
            cur.execute("DELETE FROM lb_slice_requests")
            cur.execute("TRUNCATE lb_slice_blobs")
            # The marker ends the "looking for a statistics node" notice
            # (routers/settings._notices_state): wake the channel that shows it.
            cur.execute("NOTIFY sautium_notices")


def download_and_load(progress_cb: ProgressCb = _noop, force: bool = False,
                      hold: Hold = NO_HOLD) -> Dict:
    """Full update: newest complete dump, download if needed, stage +
    aggregate + swap, stamp the marker; ``hold`` is where it gives way to the
    music. A load that was cut is finished first, from the archive it left on
    the disk where it is whole, the network not asked (as mb_dump_load's); one
    whose version another process loaded meanwhile is not loaded again.
    Returns ``{version, loaded, up_to_date}``."""
    from db_pool import db_execute
    progress_cb({"phase": "checking"})
    cut = cut_on_disk()
    if cut:
        version, expected = cut["version"], cut["sha256"]
        path = verified(_archive_path(version), expected, progress_cb, hold)
    else:
        latest = answered(latest_version, hold)
        if not latest:
            raise ConnectionError("could not reach the ListenBrainz mirror")
        version, url = latest
        if not force and loaded_version() == version and stats()["loaded"]:
            # The record of a newer one that was cut, its archive gone from
            # here and from the mirror: the tables in use were never touched
            db_execute("DELETE FROM user_settings WHERE key = %(k)s", {"k": LOADING_KEY})
            progress_cb({"phase": "done", "version": version})
            return {"version": version, "loaded": True, "up_to_date": True}
        expected = answered(lambda: expected_sha256(url), hold)   # before the 25 GB, not after
        path = download(version, url, expected, progress_cb, hold)  # resumes a partial; complete → 416, instant
    with load_lock(LB_LOAD_LOCK_KEY, hold) as take_lock:
        take_lock()
        held = stats()
        meanwhile = not force and held["loaded"] and held["version"] == version and load_cut() is None
        if not meanwhile:
            record_load(LOADING_KEY, version, expected, held["begun_bytes"], [path])
            # The tables in use were never touched: a load of a bad archive is
            # over, not one to finish
            with refusing(REFUSED_KEY, version, path, LOADING_KEY, checked=True):
                kept = stream_load(version, progress_cb, hold, locked=True)
            _mark_loaded(version, progress_cb)
    # Reclaim the archive — the data now lives in the DB, and a future update
    # downloads the (newer) version anyway.
    try:
        os.remove(path)
    except OSError:
        pass
    if meanwhile:
        progress_cb({"phase": "done", "version": version})
        return {"version": version, "loaded": True, "up_to_date": True}
    # The peer surface re-reads the marker; the launcher's P2PManager announces
    # the lbdump capability; the Offline databases block shows the version.
    db_execute("NOTIFY sautium_lb_sources")
    progress_cb({"phase": "done", "version": version})
    return {"version": version, "loaded": True, "up_to_date": False, "kept": kept}


# ── stats (cheap, for the UI) ────────────────────────────────────────────────

def stats() -> Dict:
    """reltuples estimates + on-disk size + loaded version. No count(*) scans.
    ``loaded`` needs the marker too: a slice node's lb_recording has rows
    (its artists' slices) and no dump. Read at each tick of a load: what the
    load fills beside its tables is asked nothing here (working_bytes)."""
    by = table_stats(TABLES)
    version = loaded_version()
    recordings = by.get("lb_recording", {}).get("est_rows", 0)
    size, cut = sum(v["bytes"] for v in by.values()), load_cut()
    loaded = version is not None and recordings > 0
    archives = dump_common.bytes_of(_DATA, _ARCHIVES)
    return {
        "loaded": loaded,
        "version": version,
        "total_records": sum(v["est_rows"] for v in by.values()),
        "size_bytes": size,
        # A load begun and not ended: where none runs now it was cut. A first
        # one that never came to a table left no record: its archive tells of it
        "cut": bool(cut or to_mend() or not loaded and archives),
        # ...and whether it had come to its load
        "load_cut": cut is not None,
        # What a download brought and no load has taken yet
        "kept_bytes": archives,
        # What size_bytes was as the last load that has not ended began (disk_budget)
        "begun_bytes": dump_common.begun_with(size, loaded, cut),
        "tables": len(by),
        "catalogue": {
            "recordings": recordings,
            "artists": by.get("lb_artist", {}).get("est_rows", 0),
        },
    }


def working_bytes() -> int:
    """What a load's working tables take beside the ones in use."""
    return sum(t["bytes"] for t in table_stats(_WORKING).values())


def to_write() -> Tuple[int, int]:
    """What a load queued or running has still to add (dump_common.to_write)."""
    return dump_common.to_write(SIZES, _DATA, (_ARCHIVES,), stats()["size_bytes"] + working_bytes())


def _brought(held: Dict) -> int:
    """What a load that has not ended put into the database so far, of `held` (stats)."""
    return max(0, held["size_bytes"] - held["begun_bytes"]) + working_bytes()


def cut_bytes(held: Dict) -> int:
    """What a load that was cut has on the disk: its archive and what it brought."""
    return dump_common.bytes_of(_DATA, _ARCHIVES) + _brought(held)


def disk_budget(*ahead) -> Dict:
    """Is there room for the dump (dump_common.disk_budget)? Peak = archive +
    staging + the new tables, built beside the old ones until the swap."""
    return dump_common.disk_budget(SIZES, _DATA, (_ARCHIVES,), SIZES.tables, _brought(stats()), ahead)


def delete_kept() -> int:
    """The archive a download left, removed; the bytes freed. The record of a
    load that was cut goes with it: that one changed no table in use, so with
    its archive gone nothing of it is left to finish."""
    from db_pool import db_execute
    db_execute("DELETE FROM user_settings WHERE key = %(k)s", {"k": LOADING_KEY})
    return dump_common.remove_files(_DATA, _ARCHIVES)


def delete_dump() -> Dict:
    """Remove the local statistics: TRUNCATE the lb_* tables, drop those a cut
    load left, the marker and the archives. The reverse of the wizard's opt-in. The slice ledgers go
    too — the node is a slice node again and its cycle refills what its
    artists need (NOTIFY sautium_lb_pending wakes it). Refused while a backup
    is made (dump_common.empty_tables)."""
    from db_pool import db_execute, get_conn
    freed = stats().get("size_bytes", 0)
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)", (LB_LOAD_LOCK_KEY,))
            if not cur.fetchone()[0]:
                raise RuntimeError("a dump load is running")
            try:
                with empty_tables(conn) as cur:
                    cur.execute("DROP TABLE IF EXISTS " + ", ".join(_WORKING))
                    cur.execute("TRUNCATE lb_recording, lb_artist, lb_slice_blobs")
                    cur.execute("DELETE FROM lb_slice_fetches")
                    cur.execute("DELETE FROM lb_slice_requests")
                    cur.execute("DELETE FROM user_settings WHERE key = ANY(%s)",
                                ([DB_VERSION_KEY, LOADING_KEY, REFUSED_KEY],))
            finally:
                unlock_all(conn)
    for name in os.listdir(_DATA) if os.path.isdir(_DATA) else []:
        if name.endswith(".tar.zst"):
            try:
                os.remove(os.path.join(_DATA, name))
            except OSError:
                pass
    db_execute("NOTIFY sautium_lb_sources")
    db_execute("NOTIFY sautium_lb_pending")
    logger.info("LB statistics deleted (~%.1f GB of tables freed)", freed / 1e9)
    return {"deleted": True, "freed_bytes": freed}


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Download + aggregate the ListenBrainz statistics dump")
    ap.add_argument("--force", action="store_true", help="re-download even if current")
    ap.add_argument("--load-only", metavar="VERSION",
                    help="stage + aggregate the archive already on disk for VERSION")
    args = ap.parse_args()
    cb = lambda u: logger.info("progress %s", u)
    if args.load_only:
        print(stream_load(args.load_only, cb))
        _mark_loaded(args.load_only)
    else:
        print(download_and_load(cb, force=args.force))


if __name__ == "__main__":
    main()
