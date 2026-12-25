"""Mechanics shared by the dump loaders (``mb_dump_load`` for the MusicBrainz
subset, ``lb_dump_load`` for the ListenBrainz statistics): the resumable
mirror download, the progress-counting file wrapper, checksum verification
and the index drop/rebuild helpers. One copy — a Range/resume or watcher fix
lands in both loaders at once.
"""

import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
from contextlib import contextmanager
from typing import Callable, Dict, Optional, Tuple

from desktop import machine_tier, node_backup, tls_trust

logger = logging.getLogger("dump_common")

# A file Docker mounts into every container from its data root, where the
# database's volume lies too: its device is the database's disk
_ON_DOCKERS_DISK = "/etc/hostname"


def obstacle() -> Optional[Dict]:
    """Why this machine cannot carry a database of tens of GB, or None where
    it can: the one rule for whether the offline databases are offered here,
    beside a dump already held (routers/settings._dumps_offered). The owner's
    of 2026-12-22 (B-556): the machine's own facts alone — the memory fitted
    in it (what Windows may use of it is less), under the setup's own floor, and the medium under the database, a memory card or
    a USB stick —, never the hardware profile, the AI models, their switch or
    the image: a strong machine with its models off carries them. The free
    disk is no part of it, because it changes: the job's budget answers
    (disk_budget). Both facts are read live: the memory everywhere, the medium
    in a container on Linux; one that cannot be read — a launcher's, a Docker
    Desktop's virtual disk — is no obstacle."""
    from claude_code_runner import IN_DOCKER
    fitted = machine_tier.installed_memory_gib()
    if fitted is not None and fitted < machine_tier.NANO_BELOW_RAM_GIB:
        return {"kind": "memory", "ram_gb": round(fitted, 1)}
    medium = machine_tier.medium_of(_ON_DOCKERS_DISK) if IN_DOCKER else "unknown"
    if medium in machine_tier.CARD_MEDIA:
        return {"kind": "medium", "medium": machine_tier.MEDIA[medium]}
    return None

# progress_cb(update: dict) — every loader speaks the same phase vocabulary
# (checking | downloading | verifying | loading | aggregating | indexing |
# analyzing | genres | done); the job runner turns it into a status line.
# {"backup_first": bool}, with no phase, begins and ends a wait for a backup
# (change_place).
ProgressCb = Callable[[Dict], None]


def noop(_: Dict) -> None: ...


def disk_room(data_dir: str) -> Tuple[float, float]:
    """(the GB a dump finds free, the GB kept from it) on the volume of its
    archive dir, which holds the database too in every shipped layout: what a
    launcher's model stack on its way in has still to write there
    (ml_stack.to_write) is counted as taken. Each priced the disk alone, and
    the later of the two met it full — the dump hours in."""
    import ml_stack
    try:
        free = shutil.disk_usage(data_dir if os.path.isdir(data_dir) else os.path.dirname(data_dir)).free
    except OSError:
        return 0.0, 0.0
    kept = ml_stack.to_write()
    return max(0, free - kept) / 1e9, kept / 1e9


class Hold:
    """Where a load gives way to the music (LISTEN-YIELD-1). A loader asks at
    its item boundaries only — between a download's chunks, a checksum's
    blocks, two tables, two statistics passes — never inside a transaction,
    nor while a table others read stands without its indexes: `due()` says
    HQPlayer plays here now, and calling the hold waits until it stops. This one never waits (the command line's
    loads, a checkpoint's download); the dump job passes its own."""

    def due(self) -> bool:
        return False

    def __call__(self) -> bool:
        return False


NO_HOLD = Hold()


class ProgressReader:
    """Wraps a file object, reporting bytes-read (throttled) as a consumer
    drains it — so a multi-GB COPY or decompression shows intra-step
    progress instead of a 60s stall."""

    def __init__(self, fh, on_bytes: Callable[[int], None]):
        self._fh = fh
        self._on = on_bytes
        self._read = 0
        self._last = 0.0

    def _count(self, n: int) -> None:
        if n:
            self._read += n
            now = time.monotonic()
            if now - self._last > 0.3:
                self._last = now
                self._on(self._read)

    def read(self, size: int = -1) -> bytes:
        chunk = self._fh.read(size)
        self._count(len(chunk))
        return chunk

    def readline(self, size: int = -1) -> bytes:
        line = self._fh.readline(size)
        self._count(len(line))
        return line

    def __getattr__(self, name):  # forward close/etc. to the real file
        return getattr(self._fh, name)


# ── download (resumable) ─────────────────────────────────────────────────────

# A connection's pace is judged over this many seconds at a time, against half
# of what the line has given: this many bytes a second until it is known, then
# its own best, a quarter less at each window that does not reach it
PACE_WINDOW_S = 45.0
PACE_AT_FIRST = 1_200_000
# The wait before the first try after one that brought nothing; doubled at
# each such try in a row
RETRY_WAIT_S = 3.0
# What reaches the disk at once: a connection that drops loses what it brought
# since the last of these
_CHUNK = 1 << 18


def download_resumable(url: str, path: str, progress_cb: ProgressCb = noop, *,
                       label: str, attempts: int = 5,
                       headers: Optional[Dict[str, str]] = None,
                       hold: Hold = NO_HOLD) -> None:
    """Resumable streaming download of ``url`` into ``path``. Retries on
    transport/timeout errors, RESUMING from the bytes already on disk (Range)
    — the MetaBrainz mirror intermittently drops the TLS handshake or stalls
    mid-stream, and a multi-GB transfer must survive a blip instead of
    restarting. ``attempts`` bounds the tries in a row that brought nothing:
    one that took the file further than it ever was starts the count anew, so
    a line that drops every hour still ends with the whole file. A 416 means
    the file on disk is already complete.

    A connection whose data trickles never meets the read timeout, and a
    fresh one is often fast (mirror throughput is variable), so one under
    half of the line's pace is left for another. But a slow line is no
    fault: the pace expected follows what the line gives, so a line of
    0.3 MB/s changes its connection three times and is then left to its work.
    None of that counts as a try.

    While the music plays (``hold``) the connection is closed at a chunk's
    end and the transfer resumes by Range at the stop — an idle connection
    held open for a listen would be dropped by the mirror — and that costs no
    attempt."""
    import httpx
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    t0 = time.monotonic()
    fruitless = 0
    furthest = os.path.getsize(path) if os.path.exists(path) else 0
    expected = float(PACE_AT_FIRST)
    while True:
        hold()
        have = os.path.getsize(path) if os.path.exists(path) else 0
        hdrs = dict(headers or {})
        if have:
            hdrs["Range"] = f"bytes={have}-"
        left = ""
        done = have
        try:
            with httpx.stream("GET", url, headers=hdrs,
                              timeout=httpx.Timeout(120.0, connect=30.0, read=120.0),
                              follow_redirects=True, verify=tls_trust.context()) as r:
                if r.status_code == 416:  # already fully downloaded
                    return
                resuming = r.status_code == 206
                r.raise_for_status()
                total = (have if resuming else 0) + int(r.headers.get("Content-Length", 0))
                done = have if resuming else 0
                window, in_window = time.monotonic(), 0
                with open(path, "ab" if resuming else "wb") as fh:
                    last = 0.0
                    for chunk in r.iter_bytes(_CHUNK):
                        fh.write(chunk)
                        done += len(chunk)
                        in_window += len(chunk)
                        now = time.monotonic()
                        if now - last > 0.5:  # throttle progress emits
                            last = now
                            pct = round(done / total * 100, 1) if total else 0
                            progress_cb({"phase": "downloading", "pct": pct,
                                         "downloaded_mb": round(done / 1e6),
                                         "total_mb": round(total / 1e6)})
                        if hold.due():
                            left = "gives way to the music"
                            break
                        if now - window > PACE_WINDOW_S:
                            pace = in_window / (now - window)
                            slow = pace < expected / 2
                            expected = max(pace, expected * 0.75)
                            window, in_window = now, 0
                            if slow and done != total:
                                left = f"takes another connection (this one gave {pace / 1e6:.2f} MB/s)"
                                break
            if left:
                logger.info("%s download %s at %d bytes", label, left, done)
                continue
            logger.info("%s download done in %.0fs (%.2f GB)", label,
                        time.monotonic() - t0, os.path.getsize(path) / 1e9)
            return
        except (httpx.TransportError, httpx.TimeoutException) as e:
            if done > furthest:
                furthest, fruitless = done, 0
            else:
                fruitless += 1
            logger.warning("%s download interrupted at %d bytes (%d of %d tries in a row brought "
                           "nothing): %s", label, done, fruitless, attempts, e)
            if fruitless == attempts:
                raise
            time.sleep(RETRY_WAIT_S * 2 ** max(0, fruitless - 1))


# ── checksums ────────────────────────────────────────────────────────────────

def sha256_file(path: str, on_bytes: Optional[Callable[[int], None]] = None,
                hold: Hold = NO_HOLD) -> str:
    """Hex SHA-256 of a file, 4 MiB blocks; ``on_bytes`` (throttled) carries
    the bytes hashed so far so a 20 GB verification moves a progress bar;
    ``hold`` is asked between blocks."""
    h = hashlib.sha256()
    done, last = 0, 0.0
    with open(path, "rb") as f:
        while True:
            hold()
            blk = f.read(1 << 22)
            if not blk:
                break
            h.update(blk)
            done += len(blk)
            now = time.monotonic()
            if on_bytes and now - last > 0.3:
                last = now
                on_bytes(done)
    return h.hexdigest()


def verify_sha256(path: str, expected_hex: str,
                  on_bytes: Optional[Callable[[int], None]] = None,
                  hold: Hold = NO_HOLD) -> None:
    """Fail closed: a mismatch raises, the caller decides about the file."""
    got = sha256_file(path, on_bytes, hold)
    if got != expected_hex.strip().lower():
        raise RuntimeError(f"checksum mismatch for {os.path.basename(path)}: "
                           f"expected {expected_hex}, got {got}")


# ── a table's change of place ────────────────────────────────────────────────

@contextmanager
def change_place(conn, progress_cb: ProgressCb = noop):
    """A cursor in the transaction where a table in use is dropped, renamed,
    emptied whole or given a key, no backup under way
    (node_backup.take_tables). A backup may wait an evening for the music, and
    this for it: nobody who reads the table waits meanwhile, `progress_cb`
    hears the wait begin and end, and the node's stop ends it. ``conn``: the
    shared pool's, in autocommit."""
    from db_pool import ends_with_node

    @contextmanager
    def waiting():
        progress_cb({"backup_first": True})
        try:
            with ends_with_node(conn):
                yield
        finally:
            progress_cb({"backup_first": False})
    with _in_transaction(conn) as cur:
        node_backup.take_tables(cur, waiting)
        yield cur


@contextmanager
def empty_tables(conn):
    """change_place for a Delete: a person's request, refused where a load of
    the other dump or a backup has the tables, never left waiting."""
    with _in_transaction(conn) as cur:
        if not node_backup.try_tables(cur):
            raise RuntimeError("A backup is being made. Wait until it has finished, or cancel it, then "
                               "delete the database." if node_backup.backup_under_way(cur)
                               else "a dump load is running")
        yield cur


@contextmanager
def _in_transaction(conn):
    with conn.cursor() as cur:
        cur.execute("BEGIN")
        try:
            yield cur
        except BaseException:
            if not conn.closed:
                cur.execute("ROLLBACK")
            raise
        cur.execute("COMMIT")


# ── index drop/rebuild around a bulk load ────────────────────────────────────
# COPY into indexed tables maintains every index row-by-row; copying without
# indexes + PK/UNIQUE constraints and building them after replaces incremental
# maintenance with sorted bottom-up builds (parallel on PG18, GIN included).
# A DDL snapshot persisted next to the archive makes a crash at any point
# recoverable: the next run merges it with the live catalogs and rebuilds.

def discard_other_versions(data_dir: str, archive: "re.Pattern", keep: str) -> None:
    """Delete the archives in ``data_dir`` whose name matches ``archive``, all
    but ``keep`` — another version's interrupted download — so a stale partial
    does not lie there at gigabytes. A loader's disk budget may count what an
    archive holds as fetched already, whichever version it is of: this frees
    as much before the download asks for it."""
    for name in os.listdir(data_dir) if os.path.isdir(data_dir) else []:
        path = os.path.join(data_dir, name)
        if archive.fullmatch(name) and path != keep:
            os.remove(path)
            logger.info("removed %s: not the version being downloaded", name)


def saved_index_ddl(saved_ddl_path: str) -> Dict[str, Dict[str, str]]:
    """What a load that did not end saved of its tables' indexes
    (collect_index_ddl); nothing where no such file is, or none that reads
    (one written before 2026-12-24 was not forced to the disk)."""
    try:
        with open(saved_ddl_path) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except ValueError:
        logger.error("the index definitions saved in %s cannot be read", saved_ddl_path)
        return {}


def live_index_ddl(conn, tables) -> Dict[str, Dict[str, str]]:
    """{table: {name: DDL}} for every index and PK/UNIQUE constraint, from
    the live catalogs. A constraint is its index first, then the constraint on
    it: whoever reads the table waits for the second alone, a moment, where an
    ADD CONSTRAINT by itself locks the table for the whole build."""
    ddl: Dict[str, Dict[str, str]] = {}
    with conn.cursor() as cur:
        for table in tables:
            cur.execute(
                "SELECT conname, pg_get_indexdef(conindid), "
                "       CASE contype WHEN 'p' THEN 'PRIMARY KEY' ELSE 'UNIQUE' END "
                "  FROM pg_constraint WHERE conrelid = %s::regclass AND contype IN ('p', 'u')", (table,))
            live = {name: f"{idxdef}; ALTER TABLE {table} ADD CONSTRAINT {name} {kind} USING INDEX {name}"
                    for name, idxdef, kind in cur.fetchall()}
            cur.execute(
                "SELECT indexname, indexdef FROM pg_indexes "
                "WHERE schemaname = 'public' AND tablename = %s", (table,))
            for name, idxdef in cur.fetchall():
                # constraint-owned indexes (pkey) keep the form from above
                live.setdefault(name, idxdef)
            ddl[table] = live
    return ddl


def collect_index_ddl(conn, tables, saved_ddl_path: str) -> Dict[str, Dict[str, str]]:
    """{table: {name: DDL}} for every index and PK/UNIQUE constraint, from the
    live catalogs (the source of truth — 001 drift included). Merged with the
    crash-file from an interrupted run, where the live set is already partial;
    live definitions win on name collisions. The merged snapshot is persisted
    BEFORE anything is dropped, so a crash anywhere in the load can always
    rebuild the full original set on the next run."""
    saved = saved_index_ddl(saved_ddl_path)
    if saved:
        logger.warning("resuming with saved index DDL from %s", saved_ddl_path)
    ddl = {table: {**saved.get(table, {}), **live}
           for table, live in live_index_ddl(conn, tables).items()}
    # On the disk before the first drop commits: a power cut that keeps the
    # commit must keep this
    part = saved_ddl_path + ".part"
    with open(part, "w") as f:
        json.dump(ddl, f, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(part, saved_ddl_path)
    return ddl


def watch_index_build(pid: int, i: int, n: int,
                      on_frac: Callable[[float], None],
                      stop: threading.Event) -> None:
    """Report intra-index progress from ``pg_stat_progress_create_index``
    while the loader connection is blocked inside CREATE INDEX. A 1s poll on
    a second pooled connection is the only source PG offers for utility-
    command progress (no push channel exists). Watcher failure must never
    fail the load — the bar just falls back to one step per index."""
    from db_pool import get_conn
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                while not stop.wait(1.0):
                    cur.execute(
                        "SELECT blocks_done, blocks_total, tuples_done, tuples_total "
                        "FROM pg_stat_progress_create_index WHERE pid = %s", (pid,))
                    row = cur.fetchone()
                    if not row:
                        continue
                    bd, bt, td, tt = row
                    intra = (bd / bt) if bt else ((td / tt) if tt else 0.0)
                    on_frac((i + min(intra, 1.0)) / n)
    except Exception as e:
        logger.warning("index-build progress watcher stopped: %s", e)


def is_key(statement: str) -> bool:
    """Whether an index's DDL is a PK/UNIQUE constraint's (live_index_ddl's
    form, and that of a file a release before 2026-12-24 saved)."""
    return "ADD CONSTRAINT" in statement


def rebuild_indexes(conn, ddl: Dict[str, str],
                    on_frac: Callable[[float], None], hold: Hold = NO_HOLD,
                    live: Optional[ProgressCb] = None) -> None:
    """Each build in its own transaction: SET LOCAL scopes the memory/parallel
    bump to the statement, and a write-free transaction is what allows the
    parallel (leader+workers) build path at all. ``on_frac`` gets the
    rebuild fraction [0..1], fed between indexes AND (via the watcher)
    inside each multi-minute build; ``hold`` is asked before each build,
    outside its transaction: for tables nobody reads yet alone — one in use
    is never left without its indexes for as long as an evening's listen or
    the quiet hours last. ``live``: the tables are in use, so a key, whose
    constraint wants its table alone, is built as a change of place is made,
    and this hears it wait. ``conn`` must be in autocommit mode."""
    n = len(ddl)
    if not n:
        return
    with conn.cursor() as cur:
        cur.execute("SELECT pg_backend_pid()")
        pid = cur.fetchone()[0]
    for i, stmt in enumerate(ddl.values()):
        hold()
        on_frac(i / n)
        stop = threading.Event()
        watcher = threading.Thread(target=watch_index_build,
                                   args=(pid, i, n, on_frac, stop), daemon=True)
        watcher.start()
        try:
            with (change_place(conn, live) if live and is_key(stmt) else _in_transaction(conn)) as cur:
                cur.execute("SET LOCAL maintenance_work_mem = '1GB'")
                cur.execute("SET LOCAL max_parallel_maintenance_workers = 4")
                cur.execute(stmt)
        finally:
            stop.set()
            watcher.join()
    on_frac(1.0)


def unlock_all(conn) -> None:
    """Release a session-level advisory lock held on a POOLED connection. A
    failed statement leaves an explicit transaction aborted — clear it first
    or the unlock itself would fail and the lock would outlive the load. A
    session that ended (the node's stop) let its locks go with it."""
    from psycopg2.extensions import TRANSACTION_STATUS_IDLE
    if conn.closed:
        return
    if conn.info.transaction_status != TRANSACTION_STATUS_IDLE:
        with conn.cursor() as cur:
            cur.execute("ROLLBACK")
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_unlock_all()")


def table_stats(tables) -> Dict[str, Dict[str, int]]:
    """{relname: {est_rows, bytes}} from reltuples + pg_total_relation_size —
    no count(*) scans; exact right after the loaders' ANALYZE. 0 bytes for a
    table a load replaces at that moment: its size is NULL."""
    from db_pool import db_query
    rows = db_query("""
        SELECT c.relname,
               GREATEST(c.reltuples, 0)::bigint AS est_rows,
               coalesce(pg_total_relation_size(c.oid), 0) AS bytes
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relname = ANY(%(t)s)
    """, {"t": list(tables)})
    return {r["relname"]: {"est_rows": int(r["est_rows"]), "bytes": int(r["bytes"])}
            for r in rows}
