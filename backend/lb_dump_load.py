"""Download the ready ListenBrainz statistics into the local ``lb_recording`` /
``lb_artist`` tables — the listening-statistics layer that replaced Last.fm's
per-track counts on 2026-09-20 (Last.fm's terms kept those node-local;
ListenBrainz data is CC0, so this layer travels between nodes as signed
per-artist slices, desktop/p2p/lb_slice_queries.py).

What it loads: one package of some 160 MB, the rows of both tables as COPY text
under zstd, made by this project from the ListenBrainz statistics dump
(``scripts/lb-tables.py``, which says what that dump is and how the counts come
of it). ``desktop/lb_tables.json`` names the package — its version,
the address and the SHA-256 —, so the signed release that ships this tree
vouches for its bytes, wherever they come from, and a node asks nobody which
version is the newest: a newer one comes with a newer Sautium. Until 2026-12-27
each node fetched the dump itself, an archive of 25 GB, for the same rows.

Every count is a LOWER BOUND — the dump has each user's top 1000 alone — and
every consumer treats it as a rank, never as a figure to quote.

The new tables are filled and indexed beside the old ones and SWAPPED in one
short transaction: readers are never blocked and never see an empty table.

ONE completion marker: ``user_settings['listenbrainz.db_version']``, the only
value ever signed into a slice and the only "loaded here" truth (the MB
loader's file + key pair is what let its signed version and its serve gate
disagree). It is the version of the dump the package was made from.

A load the end of its process cuts is finished at the next start where its
package is on the disk, as the MusicBrainz one is (dump_job.finish_cut): its
working tables go (mend), and it runs again from the package, which stays on
the disk until it is done, or is no good (dump_common.refusing). A person's
Cancel cuts it the same way (dump_common.Cancelled), and it is finished when
they ask for it. Its record (LOADING_KEY) says nothing of the tables in use,
which stood whole all the while.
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
from desktop import db_init, dump_sizes
from desktop.p2p import published
from dump_common import (NO_HOLD, Hold, ProgressCb, ProgressReader, change_place, copy_rows, discard_other_versions,
                         download_resumable, empty_tables, ending, load_lock, noop as _noop, reading, rebuild_indexes,
                         record_load, refusing, standing, table_stats, unlock_all, verified)

logger = logging.getLogger("lb_dump_load")

_HERE = os.path.dirname(os.path.abspath(__file__))
_DATA = os.environ.get("LB_DUMP_DIR") or os.path.normpath(os.path.join(_HERE, "..", "data", "lbdump"))

SIZES = dump_sizes.LISTENBRAINZ

_HEADERS = {"User-Agent": "Sautium/1.0 ( https://sautium.net )"}

# The package's texts (scripts/lb-tables.py packs them): member, table, columns.
# The version is no column of theirs: it is one value, the pin's
_TEXTS = (("recordings.tsv.zst", "lb_recording", "recording_mbid, listen_count, user_count, artist_mbids"),
          ("artists.tsv.zst", "lb_artist", "artist_mbid, listen_count, user_count"))
TABLES = ("lb_recording", "lb_artist")
_LEDGERS = ("lb_slice_fetches", "lb_slice_blobs", "lb_slice_requests")

# Cross-process "reload in flight" signal, held for the whole load: the slice
# server try-locks it and answers 503 while held (a slice cut from a
# half-built table would be signed and closed for good on the requester),
# slice imports queue behind it. Never MB's 0x6D626C64.
LB_LOAD_LOCK_KEY = 0x6C626C64  # "lbld"
DB_VERSION_KEY = "listenbrainz.db_version"
# A load begun and not ended: {"version", "sha256" of its package, "held", what
# the tables took as it began}. A restore takes it away (node_backup.DUMP_LOADING)
LOADING_KEY = "listenbrainz.load_under_way"
# The version whose package was no good (dump_common.refusing), until a load
# ends well. A restore takes it away too (node_backup.DUMP_REFUSED). The
# account's own refusal is `listenbrainz.refused` (listenbrainz_auth)
REFUSED_KEY = "listenbrainz.dump_refused"

# What a load fills before its tables take the old ones' places, and the
# staging tables, gigabytes, a load of the dump itself was cut in: no load has
# made one since 2026-12-27, and what one left is this family's to drop
_WORKING = ("lb_recording_new", "lb_artist_new", "lb_stage_recording", "lb_stage_artist")
# The package's own file, and the 25 GB archive a Sautium of before left
_ARCHIVES = "listenbrainz-statistics-*.tar*"
_ANY_VERSION = re.compile(r"listenbrainz-statistics-(?:tables-.+\.tar|dump-.+\.tar\.zst)")


class NotOffered(RuntimeError):
    """The server has the package no more: the last three are kept."""

    def __init__(self):
        super().__init__("The statistics made for this version of Sautium are no longer offered. Update Sautium.")


# ── version ──────────────────────────────────────────────────────────────────

def package() -> Dict:
    """The package this tree loads (published.lb_package)."""
    return published.lb_package()


def _package_path(version: str) -> str:
    return os.path.join(_DATA, f"listenbrainz-statistics-tables-{version}.tar")


def latest_version() -> str:
    """The newest version there is for this Sautium: its own tree's."""
    return package()["version"]


def loaded_version() -> Optional[str]:
    """The dump version a FULL load finished on THIS database, else None."""
    from db_pool import db_query_one
    row = db_query_one("SELECT value FROM user_settings WHERE key = %(k)s", {"k": DB_VERSION_KEY})
    if not row or row["value"] in (None, ""):
        return None
    return str(row["value"])


# ── download + verify ────────────────────────────────────────────────────────

def download(pinned: Dict, progress_cb: ProgressCb = _noop, hold: Hold = NO_HOLD) -> str:
    """Resumable download of the package, verified against the tree's sum of
    it before anything reads it."""
    import httpx
    path = _package_path(pinned["version"])
    discard_other_versions(_DATA, _ANY_VERSION, path)
    resumed = os.path.exists(path)      # begun before this, it may have been spoiled here, not by the server
    try:
        download_resumable(pinned["url"], path, progress_cb, label="ListenBrainz statistics",
                           headers=_HEADERS, hold=hold)
    except httpx.HTTPError as e:
        if dump_common.absent(e):
            raise NotOffered() from e
        if dump_common.silent(e):
            raise ConnectionError("could not reach the server that has the statistics") from e
        raise
    with nullcontext() if resumed else refusing(REFUSED_KEY, pinned["version"], path, package=pinned["sha256"]):
        return verified(path, pinned["sha256"], progress_cb, hold)


# ── the load ─────────────────────────────────────────────────────────────────

def _ensure_schema(cur) -> None:
    for table in TABLES + _LEDGERS:
        cur.execute("SELECT to_regclass(%s)", (table,))
        if cur.fetchone()[0] is None:
            raise RuntimeError(f"table {table} missing — apply the lb_* DDL (migration 020)")


def _fill(conn, path: str, version: str, progress_cb: ProgressCb, hold: Hold = NO_HOLD) -> Dict[str, int]:
    """Each text into a fresh table beside the one in use, in a transaction of
    its own (``hold`` asked before it) that made the table: so its rows go in
    frozen, and no vacuum writes them again. Returns the rows of each table."""
    import zstandard
    size = os.path.getsize(path)
    rows: Dict[str, int] = {}
    with conn.cursor() as cur:
        cur.execute("DROP TABLE IF EXISTS " + ", ".join(_WORKING))

    def _on_bytes(n: int) -> None:
        hold.cancelled()
        progress_cb({"phase": "loading", "pct": min(99, round(n / size * 100))})

    with open(path, "rb") as raw, reading(path, zstandard.ZstdError):
        with tarfile.open(fileobj=ProgressReader(raw, _on_bytes), mode="r|") as tar:
            for member in tar:
                table, columns = next(((t, c) for name, t, c in _TEXTS if name == member.name), (None, None))
                if table is None:
                    continue
                hold()
                with conn.cursor() as cur, zstandard.ZstdDecompressor().stream_reader(tar.extractfile(member)) as text:
                    cur.execute("BEGIN")
                    cur.execute(f"CREATE TABLE {table}_new (LIKE {table} INCLUDING DEFAULTS INCLUDING CONSTRAINTS)")
                    cur.execute(f"ALTER TABLE {table}_new ALTER dump_version SET DEFAULT %s", (version,))
                    copy_rows(cur, f"COPY {table}_new ({columns}) FROM STDIN (FREEZE)", text, path)
                    rows[table] = cur.rowcount
                    cur.execute(f"ALTER TABLE {table}_new ALTER dump_version DROP DEFAULT")
                    cur.execute("COMMIT")
    missing = [name for name, table, _ in _TEXTS if table not in rows]
    if missing:
        raise dump_common.BadArchive(f"the package lacks {missing}")
    return rows


def _key(table: str, column: str) -> str:
    """The key of a new table as live_index_ddl has one: its index, then the
    constraint on it. The column is NOT NULL as the old table's is (LIKE)."""
    return (f"CREATE UNIQUE INDEX {table}_pkey ON {table} USING btree ({column}); "
            f"ALTER TABLE {table} ADD CONSTRAINT {table}_pkey PRIMARY KEY USING INDEX {table}_pkey")


def _put_in_use(conn, progress_cb: ProgressCb, hold: Hold = NO_HOLD) -> None:
    """The filled tables indexed (``hold`` asked before each build), then
    swapped in for the old ones in one short transaction. They are no reader's
    until the swap, so a pause between them shows nobody half, and until it
    commits a Cancel leaves the old ones as they are."""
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
    """Fill + index + swap under the loader's advisory lock (``locked``: the
    caller has it, a whole load's load_lock); ANALYZE after. ``hold`` is asked
    between statements, under the lock: the slice server answers 503 while it
    is held, as for the whole load. Returns the rows of each table."""
    from db_pool import get_conn
    path = _package_path(version)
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
                rows = _fill(conn, path, version, progress_cb, hold)
                _put_in_use(conn, progress_cb, hold)
        finally:
            unlock_all(conn)
        progress_cb({"phase": "analyzing"})
        with conn.cursor() as cur:
            for i, t in enumerate(TABLES):
                hold()
                progress_cb({"phase": "analyzing", "table": t,
                             "pct": round(i / len(TABLES) * 100)})
                cur.execute(f"ANALYZE {t}")
    logger.info("statistics of %s loaded in %.0fs: %s", version, time.monotonic() - t0, rows)
    return rows


# ── orchestrator ─────────────────────────────────────────────────────────────

def load_cut() -> Optional[Dict]:
    """The load this node began and has not ended (LOADING_KEY). A cut one
    where no load runs."""
    from db_pool import db_query_one
    row = db_query_one("SELECT value FROM user_settings WHERE key = %(k)s", {"k": LOADING_KEY})
    return row["value"] if row else None


def cut_on_disk() -> Optional[Dict]:
    """load_cut, where its package is this tree's, by its sum, and on the
    disk: it is finished with no network asked. One of another version, or of
    the dump itself (before 2026-12-27), whose version may be the package's
    too, is not finished but made anew."""
    cut, pinned = load_cut(), package()
    return (cut if cut and cut["sha256"] == pinned["sha256"] and os.path.exists(_package_path(pinned["version"]))
            else None)


def refused(bad: Dict, version: str) -> bool:
    """Whether the package of the tree's `version` is what `bad`, the record
    of a refusal, was made of: by its sum, for the next release may name the
    same dump's package mended, and one of before 2026-12-27 was the dump."""
    return bad.get("package") == package()["sha256"]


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
    """Full update: the tree's package, downloaded if it is not on the disk
    whole, filled + indexed + swapped in, the marker stamped; ``hold`` is where
    it gives way to the music. A load that was cut is finished first, the
    network not asked (as mb_dump_load's); one whose version another process
    loaded meanwhile is not loaded again, nor is one no later than what is
    held: what a node made of a dump of its own may be. Returns ``{version,
    loaded, up_to_date}``."""
    from db_pool import db_execute
    progress_cb({"phase": "checking"})
    pinned = package()
    version, expected = pinned["version"], pinned["sha256"]
    if cut_on_disk():
        path = verified(_package_path(version), expected, progress_cb, hold)
    else:
        if not force and (loaded_version() or "") >= version and stats()["loaded"]:
            # The record of another version that was cut, its package gone:
            # the tables in use were never touched
            db_execute("DELETE FROM user_settings WHERE key = %(k)s", {"k": LOADING_KEY})
            discard_other_versions(_DATA, _ANY_VERSION, _package_path(version))
            progress_cb({"phase": "done", "version": version})
            return {"version": version, "loaded": True, "up_to_date": True}
        path = download(pinned, progress_cb, hold)  # resumes a partial; complete → 416, instant
    with load_lock(LB_LOAD_LOCK_KEY, hold) as take_lock:
        take_lock()
        held = stats()
        meanwhile = not force and held["loaded"] and held["version"] == version and load_cut() is None
        if not meanwhile:
            record_load(LOADING_KEY, version, expected, held["begun_bytes"], [path])
            # The tables in use were never touched: a load of a bad package is
            # over, not one to finish
            with refusing(REFUSED_KEY, version, path, LOADING_KEY, checked=True, package=expected):
                rows = stream_load(version, progress_cb, hold, locked=True)
            _mark_loaded(version, progress_cb)
    # Reclaim the package — the data now lives in the DB, and a future update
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
    return {"version": version, "loaded": True, "up_to_date": False, "rows": rows}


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
    """What a load that was cut has on the disk: its package and what it brought."""
    return dump_common.bytes_of(_DATA, _ARCHIVES) + _brought(held)


def disk_budget(*ahead) -> Dict:
    """Is there room for the statistics (dump_common.disk_budget)? Peak =
    package + the new tables, built beside the old ones until the swap."""
    return dump_common.disk_budget(SIZES, _DATA, (_ARCHIVES,), SIZES.tables, _brought(stats()), ahead)


def delete_kept() -> int:
    """The package a download left, removed; the bytes freed. The record of a
    load that was cut goes with it: that one changed no table in use, so with
    its package gone nothing of it is left to finish."""
    from db_pool import db_execute
    db_execute("DELETE FROM user_settings WHERE key = %(k)s", {"k": LOADING_KEY})
    return dump_common.remove_files(_DATA, _ARCHIVES)


def delete_dump() -> Dict:
    """Remove the local statistics: TRUNCATE the lb_* tables, drop those a cut
    load left, the marker and the package. The reverse of the wizard's opt-in.
    The slice ledgers go too — the node is a slice node again and its cycle
    refills what its artists need (NOTIFY sautium_lb_pending wakes it).
    Refused while a backup is made (dump_common.empty_tables)."""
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
    db_execute("NOTIFY sautium_lb_sources")
    db_execute("NOTIFY sautium_lb_pending")
    dump_common.remove_files(_DATA, _ARCHIVES)
    logger.info("LB statistics deleted (~%.1f GB of tables freed)", freed / 1e9)
    return {"deleted": True, "freed_bytes": freed}


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Download + load the ready ListenBrainz statistics")
    ap.add_argument("--force", action="store_true", help="load again even if current")
    print(download_and_load(lambda u: logger.info("progress %s", u), force=ap.parse_args().force))


if __name__ == "__main__":
    main()
