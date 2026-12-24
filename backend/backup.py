"""Node backup on the backend — `python -m backup create|inspect|restore|selftest`,
plus the share export / import (`export`, `import` — backend/share.py) and the
life-data merge out of one's own backup (`merge` — backend/life_merge.py).

The format and the database drivers are `desktop/node_backup.py`; this module
binds them to a node — its database, identity dir, backup dir and PostgreSQL
tools — and is the ONE implementation of "make a backup" for every caller:

  * the Docker node's weekly task: `docker exec sautium-backend python -m
    backup create` (sautium-private/scripts/backup.sh) — no password since
    2026-11-26 (SEC-S5: the backup is keyed on the node's own seed). Entry
    point, subcommand, the default output dir (BACKUP_DIR,
    `/app/data/backup`) and the `.sbk` suffix are a contract that script
    relies on; a non-zero exit is its failure signal; with no flag it waits
    while HQPlayer plays on this machine (below);
  * the launcher's Settings & Tools › Backup & Restore › "Create backup…", which runs
    this same CLI on the backend interpreter (desktop/backup_task.py) with
    `--now --progress-json --cancel-on-stdin`, and the Web UI's "Back up
    now" (backend/backup_job.py), the same;
  * a hand-run CLI on either interpreter — `--now` when the person wants it
    beside the music.

Two runtimes, one module. Under the launcher the backend's configuration is
`<data_dir>/backend.env` — service_manager hands it to the backend process,
but a hand-run `python -m backup` has no such parent — so the CLI loads
that file into its environment BEFORE `config` builds its Settings: the same
DSN, identity dir, BACKUP_DIR and PG_BIN (pgsql/bin) the backend runs with
(config_manager.bootstrap_launcher_env). In a container there is no such
file and compose has set the environment. Outside a container with no such
file it refuses (since 2026-12-14, B-432): `config`'s default database is a
Docker node's on a host that runs one beside the launcher.

The policy is the same everywhere. The file is keyed on the node's own seed
(node_backup.backup_kek: the key p2p_identity.load_signing_key reads, never
derived here), so nothing is typed: a backup is made by whoever may run this
CLI on the node, and opened — restore, inspect, merge — by a node that holds
that key or keeps it among the keys it retired. pg_dump runs at below-normal
priority, and the job pauses while HQPlayer plays on this machine — unless a
person started it (`--now`, since 2026-12-01: the Web UI's and the launcher's
button, and a hand-run CLI that says so, run beside the music; the weekly
task waits as before, and gives its place to a person's that comes while it
waits — B-244: create(), PlaybackHold.sole_maker). That is known to the backend process
and the job runs in another, so the signal crosses through PostgreSQL: the
backend holds a session advisory lock (PLAYBACK_LOCK_KEY) for as long as
HQPlayer plays on this machine (PlaybackSignal, moved at the edge of the one
switch, load_meter.listening), and the job waits on that lock between reads
(PlaybackHold) —
`pg_advisory_lock` blocks in the server until the holder releases, so the
wait is an event, not a poll, and a backend that dies takes its lock with
it, so the job can never hang on a stale flag.

The Web UI makes a backup and never hands one over (since 2026-11-19,
backend/backup_job.py: this same CLI as a child of the backend): the file
stays in the node's backup folder and leaves by a disk or a share. There is
deliberately no download (the surface of before was removed 2026-09-14): a
browser cannot receive a 3 GB file, and the file holds the node's whole
database.
"""

import argparse
import json
import logging
import selectors
import shutil
import socket
import sys
import threading
from pathlib import Path
from typing import Callable, Dict, List, Optional

import psycopg2
import psycopg2.errors

# The CLI's own run alone: the backend imports this module for its locks,
# with the environment its parent gave it
if __name__ == "__main__":
    from desktop.config_manager import bootstrap_launcher_env
    bootstrap_launcher_env("backup")

from config import build_identity, settings  # noqa: E402
from desktop import node_backup as nb  # noqa: E402
from desktop.backup_task import left_out_words  # noqa: E402

logger = logging.getLogger(__name__)

MIN_FREE_BYTES = 3 * 1024 ** 3
# One key, one meaning: HQPlayer plays on this machine (load_meter.listening).
# Held by the backend's session while it does; waited on by a running backup.
from desktop.p2p.load_meter import PLAYBACK_LOCK_KEY  # noqa: E402
MAKING_LOCK_KEY = 0x5342434B          # "SBCK": one backup of a node being made
# Held by a person's backup from its taking the place of a weekly one that
# waits for the music to its own end (B-244)
SUPERSEDE_LOCK_KEY = 0x53425350       # "SBSP"
# Said as a maker takes the making's lock and as it lets it go (PlaybackHold:
# say_making, close): the pages' This machine reads again what keeps its
# acts from going (routers/host.machine_state's `busy`, the word `backup`).
# A maker killed outright says nothing — its lock goes with its session —
# but the Web UI's job, its parent, says it at the child's end
# (backup_job._follow); a killed console's or weekly task's is right again
# at the page's next read. The act's own try of the lock is the guard either way.
MAKING_CHANNEL = "sautium_backup_making"

# The session of a backup being made (the making's lock) that waits for the
# music (the playback lock asked, not granted): a weekly maker paused. Its pid.
_WAITING_MAKER_SQL = """
    SELECT m.pid
      FROM pg_locks m
      JOIN pg_locks w ON w.pid = m.pid AND w.database = m.database
     WHERE m.locktype = 'advisory' AND m.granted AND m.mode = 'ExclusiveLock'
       AND m.database = (SELECT oid FROM pg_database WHERE datname = current_database())
       AND m.objsubid = 1 AND ((m.classid::bigint << 32) | m.objid::bigint) = %(making)s
       AND w.locktype = 'advisory' AND NOT w.granted
       AND w.objsubid = 1 AND ((w.classid::bigint << 32) | w.objid::bigint) = %(playback)s
"""


# ---------------------------------------------------------------------------
# This node
# ---------------------------------------------------------------------------

def backup_dir() -> Path:
    return Path(settings.backup_dir)


def pg_target(dbname: Optional[str] = None) -> nb.PgTarget:
    """The node's database. Docker's role is a superuser already; the
    launcher's cluster has `postgres` (superuser) and `sautium` (the app)
    under one password (desktop/db_init.create_database), and a restore
    needs the former to create and swap databases."""
    from claude_code import is_launcher_mode
    launcher = is_launcher_mode()
    return nb.PgTarget(
        host=settings.postgres_host, port=settings.postgres_port,
        dbname=dbname or settings.postgres_db,
        user=settings.postgres_user, password=settings.postgres_password,
        admin_user="postgres" if launcher else None,
        admin_password=settings.postgres_password if launcher else None,
        pg_bin=Path(settings.pg_bin) if settings.pg_bin else None)


def identity_dir() -> Optional[Path]:
    if not settings.p2p_identity_dir:
        return None
    d = Path(settings.p2p_identity_dir)
    return d if d.is_dir() else None


def this_machine() -> dict:
    """This machine as a backup names it and a restore compares it
    (node_backup.machine_facts), kept in the node's own folder: the
    launcher's local data folder (never the roaming config one, which a
    domain profile carries to another PC), a Docker node's /app/data."""
    if Path("/.dockerenv").exists() or Path("/run/.containerenv").exists():
        return nb.machine_facts(Path(settings.data_dir))
    from desktop.config_manager import get_data_dir
    return nb.machine_facts(get_data_dir())


def node() -> Optional[dict]:
    """{"username", "pubkey"} of this node's account, or None."""
    from p2p_identity import resolve_identity
    ident = resolve_identity(settings)
    if not ident or not ident.get("username"):
        return None
    return {"username": ident["username"], "pubkey": ident["public_key_hex"].lower()}


def held_seeds(to: str) -> List[bytes]:
    """The seeds this node opens a backup with: its live key's, then its
    retired keys' (node_backup.seeds_held — Refused, in words, with no key
    here yet; `to` names the act)."""
    from p2p_identity import load_signing_key
    return nb.seeds_held(load_signing_key(settings), identity_dir(), to=to)


def _fmt_bytes(n: int) -> str:
    if n >= 1024 ** 3:
        return f"{n / 1024 ** 3:.1f} GB"
    return f"{n / 1024 ** 2:.0f} MB"


# ---------------------------------------------------------------------------
# Playback signal — backend side (holder) and job side (waiter)
# ---------------------------------------------------------------------------

class PlaybackSignal:
    """Owned by the backend (main.py): the switch `load_meter.listening` —
    HQPlayer plays on this machine — as a session advisory lock another
    process can wait on: a backup child (PlaybackHold), a launcher's passes
    (load_meter.PlaybackLockFollower). Moved at the switch's edge, on a
    thread of its own (the edge comes from the music's status path, which
    must not wait on the database): the take blocks in the server — a
    waiter's momentary shared hold costs that moment, never a lost take —
    and every move is said on LISTENING_CHANNEL, the follower's rising edge.

    While it holds the lock the thread watches the lock's connection as well
    as the edges: a session that goes (PostgreSQL restarted, the session
    ended) is an event on its socket, and the lock is taken again on a new
    connection while the music still plays. A connection that cannot be
    made is said and tried again with a back-off — the database's trouble,
    the one wait here with a timeout."""

    RETRY_S = (2, 5, 15, 30)

    def __init__(self, dsn: str, switch=None):
        from desktop.p2p import load_meter
        self._dsn = dsn
        self._switch = switch if switch is not None else load_meter.listening
        self._lock = threading.Lock()
        self._held = False
        self._stopping = False
        self._conn = None
        self._wake_r, self._wake_w = socket.socketpair()
        # Subscribed before the first read: an edge between the two is the
        # state read
        self._switch.subscribe(self._on_edge)
        with self._lock:
            self._want = self._switch.active
        self._thread = threading.Thread(target=self._run, daemon=True, name="playback-signal")
        self._thread.start()

    def _on_edge(self, active: bool) -> None:
        # The switch's state, not the edge's: its two setters (the node's
        # status, the watch of HQPlayer here) may hand edges in either order
        with self._lock:
            self._want = self._switch.active
        self._poke()

    def _poke(self) -> None:
        try:
            self._wake_w.send(b"x")
        except OSError:
            pass                        # closed: the signal is stopping

    def _run(self) -> None:
        failures = 0
        with selectors.DefaultSelector() as sel:
            sel.register(self._wake_r, selectors.EVENT_READ)
            while True:
                with self._lock:
                    if self._stopping:
                        return
                    want = self._want
                if want != self._held:
                    try:
                        self._move(want)
                        failures = 0
                        continue
                    except psycopg2.Error as e:
                        if self._stopping:
                            return
                        logger.warning("playback signal: %s", str(e).strip())
                        self._drop()
                        timeout = self.RETRY_S[min(failures, len(self.RETRY_S) - 1)]
                        failures += 1
                else:
                    timeout = None
                # An edge, a stop — or, holding, the lock's session going
                watched = self._conn.fileno() if self._held and self._conn is not None else None
                if watched is not None:
                    sel.register(watched, selectors.EVENT_READ)
                try:
                    ready = sel.select(timeout)
                finally:
                    if watched is not None:
                        sel.unregister(watched)
                for key, _ in ready:
                    if key.fileobj is self._wake_r:
                        self._wake_r.recv(4096)
                    else:
                        self._lost()

    def _lost(self) -> None:
        """The lock's connection has something to say: an error is its end
        (the lock went with the session), taken again by the loop."""
        try:
            self._conn.poll()
        except psycopg2.Error as e:
            logger.warning("playback signal: the lock's session went (%s) — taken again",
                           str(e).strip())
            self._drop()

    def _move(self, playing: bool) -> None:
        from desktop.p2p.load_meter import LISTENING_CHANNEL
        if self._conn is None or self._conn.closed:
            self._conn = psycopg2.connect(self._dsn, keepalives=1, keepalives_idle=30,
                                          keepalives_interval=10, keepalives_count=3)
            self._conn.autocommit = True
            self._held = False
        with self._conn.cursor() as cur:
            if playing:
                cur.execute("SELECT pg_advisory_lock(%s)", (PLAYBACK_LOCK_KEY,))
            else:
                cur.execute("SELECT pg_advisory_unlock(%s)", (PLAYBACK_LOCK_KEY,))
            self._held = playing
            cur.execute("SELECT pg_notify(%s, %s)", (LISTENING_CHANNEL, "1" if playing else "0"))

    def _drop(self) -> None:
        conn, self._conn = self._conn, None
        self._held = False
        if conn is not None:
            try:
                conn.close()
            except psycopg2.Error:
                pass

    def close(self) -> None:
        self._switch.unsubscribe(self._on_edge)
        with self._lock:
            self._stopping = True
        conn = self._conn
        if conn is not None:
            try:
                conn.cancel()           # a take waiting in the server ends at once
            except psycopg2.Error:
                pass
        self._poke()
        self._thread.join(2.0)
        self._drop()
        self._wake_w.close()
        self._wake_r.close()


class _GaveWay(Exception):
    """A person's backup takes the place of this one, which waited for the
    music (B-244): raised out of the writer's wait, its part removed."""


class PlaybackHold:
    """The job's side: a dedicated session that returns at once while nobody
    plays and otherwise blocks on the lock until the backend releases it.
    `cancel()` from another thread aborts a blocked wait (the server cancels
    the statement) so a cancelled job does not outlive the music. Its locks
    are taken per statement (autocommit: a transaction's lock goes with it)
    except the making's, which is the session's."""

    def __init__(self, dsn: str):
        self._conn = psycopg2.connect(dsn)
        self._conn.autocommit = True

    def sole_maker(self, person: bool = False) -> bool:
        """One backup of a node at a time, whoever makes it — the Web UI's
        job, the weekly task, a hand-run CLI: this session's lock until it
        closes. A second maker would take the first's part file for a dead
        job's and delete it under it. A person's backup (`person`, B-244)
        takes the place of one that waits for the music — the weekly task's:
        that one gives way at once (its wait cancelled, or at its next read
        should the music have stopped meanwhile) and this one is made now;
        True when it did. Otherwise a second maker is refused."""
        with self._conn.cursor() as cur:
            try:
                cur.execute("SELECT pg_try_advisory_lock(%s)", (MAKING_LOCK_KEY,))
                if cur.fetchone()[0]:
                    return False
                if person:
                    cur.execute(_WAITING_MAKER_SQL, {"making": MAKING_LOCK_KEY,
                                                     "playback": PLAYBACK_LOCK_KEY})
                    waiting = cur.fetchone()
                    if waiting is not None:
                        # One person's backup takes its place; another person's is refused
                        cur.execute("SELECT pg_try_advisory_lock(%s)", (SUPERSEDE_LOCK_KEY,))
                        if cur.fetchone()[0]:
                            cur.execute("SELECT pg_cancel_backend(%s)", (waiting[0],))
                            if cur.fetchone()[0]:
                                cur.execute("SELECT pg_advisory_lock(%s)", (MAKING_LOCK_KEY,))
                                return True
                            # Not signalled: it ended meanwhile, its locks
                            # with it — made now if the making is free, never
                            # waiting for the music
                            cur.execute("SELECT pg_advisory_unlock(%s)", (SUPERSEDE_LOCK_KEY,))
                            cur.execute("SELECT pg_try_advisory_lock(%s)", (MAKING_LOCK_KEY,))
                            if cur.fetchone()[0]:
                                return False
            except psycopg2.errors.QueryCanceled:
                raise nb.Cancelled("backup cancelled")
        raise nb.Refused("another backup of this node is being made — wait for it to end")

    def wait(self, on_pause: Optional[Callable[[], None]] = None) -> None:
        """Before a read of a maker the music pauses: returns while nobody
        plays; raises _GaveWay once a person's backup takes its place."""
        with self._conn.cursor() as cur:
            try:
                # Shared: waiters never wait on one another, only on the backend
                cur.execute("SELECT pg_try_advisory_xact_lock_shared(%s), "
                            "pg_try_advisory_xact_lock_shared(%s)",
                            (PLAYBACK_LOCK_KEY, SUPERSEDE_LOCK_KEY))
                free, kept = cur.fetchone()
                if not kept:
                    raise _GaveWay()
                if free:
                    return
                if on_pause is not None:
                    on_pause()
                cur.execute("SELECT pg_advisory_xact_lock_shared(%s)", (PLAYBACK_LOCK_KEY,))
            except psycopg2.errors.QueryCanceled:
                if not self._kept(cur):
                    raise _GaveWay()
                raise nb.Cancelled("backup cancelled")

    @staticmethod
    def _kept(cur) -> bool:
        """No person's backup takes this one's place."""
        cur.execute("SELECT pg_try_advisory_xact_lock_shared(%s)", (SUPERSEDE_LOCK_KEY,))
        return cur.fetchone()[0]

    def give_place(self, cancelled: Callable[[], bool]) -> None:
        """This maker gave way to a person's backup: the making's lock let
        go, it waits for that backup's end (its session holds the supersede
        lock to its close) and takes the making's lock again. Only its own
        Cancel (`cancelled()`) ends it: the person's signal may land here
        rather than at the wait it was meant for — when the music stopped
        between the person's look and its cancel, this maker gave way at its
        next read — and then the statement is asked again."""
        with self._conn.cursor() as cur:
            for statement in ("SELECT pg_advisory_unlock(%s)",
                              "SELECT pg_advisory_xact_lock_shared(%s)",
                              "SELECT pg_advisory_lock(%s)"):
                key = SUPERSEDE_LOCK_KEY if "shared" in statement else MAKING_LOCK_KEY
                while True:
                    # Looked at before each statement too: a Cancel that
                    # reached the session between two of them was dropped
                    if cancelled():
                        raise nb.Cancelled("backup cancelled")
                    try:
                        cur.execute(statement, (key,))
                        break
                    except psycopg2.errors.QueryCanceled:
                        pass

    def cancel(self) -> None:
        try:
            self._conn.cancel()
        except psycopg2.Error:
            pass

    def say_making(self) -> None:
        with self._conn.cursor() as cur:
            cur.execute("SELECT pg_notify(%s, 'made')", (MAKING_CHANNEL,))

    def close(self) -> None:
        try:
            with self._conn.cursor() as cur:
                # Let go before it is said: a page that reads at the word finds it free
                cur.execute("SELECT pg_advisory_unlock_all()")
                cur.execute("SELECT pg_notify(%s, 'ended')", (MAKING_CHANNEL,))
            self._conn.close()
        except psycopg2.Error:
            pass


class CancelToken:
    """Request-from-anywhere cancellation: sets the flag the writer loop
    checks between reads and aborts a wait blocked on the playback lock."""

    def __init__(self):
        self.event = threading.Event()
        self._hold: Optional[PlaybackHold] = None

    def request(self) -> None:
        self.event.set()
        if self._hold is not None:
            self._hold.cancel()


# ---------------------------------------------------------------------------
# Create — the one entry every caller goes through
# ---------------------------------------------------------------------------

def create(*, out_dir: Optional[Path] = None,
           progress: Optional[nb.ProgressFn] = None,
           cancel: Optional[CancelToken] = None,
           beside_music: bool = False) -> dict:
    """Write this node's backup, keyed on its own seed — an anonymous
    account's too (SEC-S5 §16: its identity file opens it on another
    machine). It waits between reads while HQPlayer plays on this machine
    (PlaybackHold) — the weekly task's way — unless `beside_music`: a person
    started it and it runs at once (B-214), in the place of a weekly one
    that waits for the music (B-244: that one gives way, and this one's
    result says `took_place`). A maker that gave way waits for the person's
    backup to end and takes its file for its own (`made_by_person`: it
    stands for the week — the weekly task uploads the newest file); should
    that one end with no file, it makes its own after all. Raises
    node_backup errors (Refused, Cancelled, BackupError); returns
    node_backup.create_backup's result."""
    from p2p_identity import load_signing_key

    progress = progress or (lambda *_a, **_k: None)
    cancel = cancel or CancelToken()
    seed = nb.live_seed(load_signing_key(settings), identity_dir(), to="back up")
    ident = node()
    if ident is None:
        raise nb.Refused("this node's key has no account — nothing to name the backup by")

    hold = PlaybackHold(settings.database_url)

    def wait_ok() -> None:
        if cancel.event.is_set() or beside_music:
            return                                   # Cancelled is create_backup's to raise
        hold.wait(on_pause=lambda: progress("paused", reason="playback"))

    # A Cancel ends the wait for a weekly maker to give way, and a wait for
    # the person's backup that took this one's place
    cancel._hold = hold
    try:
        took_place = hold.sole_maker(person=beside_music)
        hold.say_making()
        out = Path(out_dir) if out_dir else backup_dir()
        out.mkdir(parents=True, exist_ok=True)
        have = _room(out)
        version = build_identity()
        while True:
            try:
                result = nb.create_backup(
                    out, target=pg_target(), seed=seed, username=ident["username"],
                    identity_dir=identity_dir(),
                    app_commit=version["commit"], app_build=version["build"],
                    machine=this_machine(),
                    progress=progress, cancel=cancel.event, wait_ok=wait_ok)
                return {**result, "took_place": True} if took_place else result
            except _GaveWay:
                if cancel.event.is_set():
                    raise nb.Cancelled("backup cancelled")
            progress("gave_way")
            hold.give_place(cancel.event.is_set)
            made = [p for p in out.glob("*" + nb.FILE_SUFFIX) if p not in have]
            if made:
                newest = max(made, key=lambda p: p.stat().st_mtime)
                return {"path": newest, "size": newest.stat().st_size, "made_by_person": True}
            logger.info("the backup that took this one's place ended with no file: this one is made")
            _room(out)              # the sole maker again: what that one left is a dead job's
    finally:
        cancel._hold = None
        hold.close()


def _room(out: Path) -> list:
    """The sole maker's start in `out`: a dead job's part cleared, room for
    one more backup, refused without; the backups there, oldest first."""
    # A .part is a job that died with its process (a live one removes its
    # own on failure, and no other is being made: sole_maker) — never a
    # file worth keeping.
    for stale in out.glob("*" + nb.PART_SUFFIX):
        stale.unlink(missing_ok=True)
    have = sorted(out.glob("*" + nb.FILE_SUFFIX), key=lambda p: p.stat().st_mtime)
    last = have[-1].stat().st_size if have else 0
    need = max(2 * last, MIN_FREE_BYTES) if last else MIN_FREE_BYTES
    free = shutil.disk_usage(out).free
    if free < need:
        raise nb.Refused(f"not enough space in {out}: {_fmt_bytes(free)} free, "
                         f"{_fmt_bytes(need)} needed")
    return have


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

class _Terminal:
    """stdout as a person sees it: one line redrawn in place (a counter), or
    lines of their own. A log line goes to the same screen on stderr, and the
    logging handler ends a redrawn line before it (main), so the two never
    share a line."""

    def __init__(self):
        self._lock = threading.RLock()
        self._drawn = 0

    def draw(self, text: str) -> None:
        with self._lock:
            # a line wider than the window wraps, and \r then redraws only its last part
            width = shutil.get_terminal_size((100, 24)).columns - 1
            text = text[:width]
            sys.stdout.write("\r" + text.ljust(min(self._drawn, width)))
            sys.stdout.flush()
            self._drawn = len(text)

    def end(self) -> None:
        with self._lock:
            if self._drawn:
                sys.stdout.write("\n")
                sys.stdout.flush()
                self._drawn = 0

    def say(self, text: str) -> None:
        with self._lock:
            self.end()
            sys.stdout.write(text + "\n")
            sys.stdout.flush()

    def before_log(self, _record) -> bool:
        self.end()
        return True


TERMINAL = _Terminal()

# The restore's words for its steps around the data (node_backup.restore_step
# names the items after it)
_RESTORE_SAYS = {"migrating": "bringing the database to this version and this machine",
                 "swapping": "putting the restored database in place"}


def restore_start_words(up_to_minutes: Optional[int]) -> List[str]:
    """The restore's first lines, before its first byte: what it may take
    here, and that it must not be stopped — a stopped restore keeps nothing
    of its work (node_backup.restore_database drops its scratch database and
    leaves the node's as it was)."""
    return [(f"This restore may take up to about {up_to_minutes} minutes on this machine."
             if up_to_minutes else "This restore may take a while.")
            + " Do not stop it: a restore stopped half-way keeps nothing, and the next one starts from the beginning.",
            "Some of its steps stand on one line for minutes; the line moves when the next step begins."]


# A person's backup that took the place of a weekly one waiting for the music
# (B-244), said under its result
_TOOK_PLACE = ("it took the place of the backup that was waiting while HQPlayer played (the weekly one): "
               "that one takes this file as its own")


class HumanProgress:
    """The terminal form: redrawn counters (the weekly task's log filter
    strips `counting…` / `dumping…` / `identity…` lines — keep those words)."""

    def __init__(self):
        self._step: Optional[str] = None

    def __call__(self, phase: str, **f) -> None:
        if phase == "preparing" and "up_to_minutes" in f:
            for line in restore_start_words(f["up_to_minutes"]):
                TERMINAL.say(line)
            return
        if phase == "restoring":
            total = f.get("total")
            # Its end is the dump's: what follows it in the file, the identity
            # documents, is a few KB read at once
            b = total if f.get("done") and total else (f.get("bytes") or 0)
            TERMINAL.draw(f"loading the data… {b / 1e6:,.0f} MB" + (f" / {total / 1e6:,.0f} MB" if total else "")
                          + f" · {nb.said_duration(f.get('elapsed') or 0)}")
            if f.get("done"):
                TERMINAL.end()
        elif phase == "building":
            if f["kind"] != self._step:
                TERMINAL.end()
                self._step = f["kind"]
            of = f" of {f['of']:,}" if f.get("of") else ""
            TERMINAL.draw(f"{nb.restore_step(f['kind'])}… {f['n']:,}{of} · "
                          f"{nb.said_duration(f['elapsed'])} · {f['name']}")
        elif phase in _RESTORE_SAYS:
            TERMINAL.say(f"{_RESTORE_SAYS[phase]}… · {nb.said_duration(f['elapsed'])}")
        elif phase in ("dumping", "reading"):
            b = f.get("bytes") or 0
            total = f.get("total")
            TERMINAL.draw(f"{phase}… {b / 1e6:,.0f} MB" + (f" / {total / 1e6:,.0f} MB" if total else ""))
        elif phase in ("writing", "importing") and f.get("tracks"):
            TERMINAL.draw(f"{phase}… {f.get('tracks_done', 0):,} / {f['tracks']:,} tracks")
        elif phase == "scope" and f:
            TERMINAL.say(f"scope: {f.get('albums', 0):,} albums, {f.get('tracks', 0):,} tracks, "
                         f"{f.get('artists', 0):,} artists")
        elif phase == "verifying":
            TERMINAL.draw(f"verifying… {f.get('lines', 0):,} lines")
        elif phase == "loading":
            TERMINAL.say(f"{f.get('table')}: {f.get('rows', 0):,} rows")
        elif phase == "merging" and f.get("what"):
            TERMINAL.say(f"merging {f['what']}…")
        elif phase == "paused":
            TERMINAL.say("paused while playing: HQPlayer plays on this machine, and the backup goes on by itself when "
                         "the music stops — or run `backup create --now`: a backup made beside the music takes this "
                         "one's place…")
        elif phase == "gave_way":
            TERMINAL.say("a backup a person started takes the place of this one, which waited while HQPlayer "
                         "played — waiting for it to end…")
        else:
            TERMINAL.say(f"{phase}…")

    def done(self, result: dict) -> None:
        if result.get("made_by_person"):
            TERMINAL.say("this week's backup is the one a person started in this one's place:")
            TERMINAL.say(f"{result['path']}  {result['size']:,} bytes")
            return
        TERMINAL.say(f"{result['path']}  {result['size']:,} bytes  sha256 {result['sha256']}")
        if result.get("took_place"):
            TERMINAL.say(_TOOK_PLACE)

    def failed(self, message: str) -> None:
        TERMINAL.end()
        print(f"error: {message}", file=sys.stderr)

    def cancelled(self) -> None:
        TERMINAL.say("cancelled")


class JsonProgress:
    """One JSON object per line on stdout — what the launcher reads."""

    def _emit(self, obj: dict) -> None:
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()

    def __call__(self, phase: str, **f) -> None:
        self._emit({"phase": phase, **{k: v for k, v in f.items() if v is not None}})

    def done(self, result: dict) -> None:
        self._emit({"phase": "done", "path": str(result["path"]), "name": result["path"].name,
                    "size": result["size"],
                    **{k: result[k] for k in ("sha256", "dump_size", "took_place", "made_by_person")
                       if k in result}})

    def failed(self, message: str) -> None:
        self._emit({"phase": "error", "message": message})

    def cancelled(self) -> None:
        self._emit({"phase": "cancelled"})


def watch_stdin_for_cancel(token: CancelToken, stream=None) -> threading.Thread:
    """`--cancel-on-stdin`: a line saying `cancel` — or the end of the stream,
    which is the parent going away — cancels the job. Off by default: the
    weekly task's stdin is /dev/null and must not count as a cancel."""
    def watch() -> None:
        for line in (stream or sys.stdin):
            if line.strip().lower() == "cancel":
                break
        token.request()
    t = threading.Thread(target=watch, daemon=True, name="backup-stdin")
    t.start()
    return t


def _cmd_create(args) -> int:
    printer = JsonProgress() if args.progress_json else HumanProgress()
    token = CancelToken()
    if args.cancel_on_stdin:
        watch_stdin_for_cancel(token)
    out = Path(args.out) if args.out else None
    result = _told(printer, token, "written", out or backup_dir(),
                   lambda: create(out_dir=out, progress=printer, cancel=token, beside_music=args.now))
    if result is None:
        return 1
    printer.done(result)
    if not args.progress_json:                  # a launcher's window and the page say it themselves
        from backup_job import identity_words
        words = identity_words()
        if words:
            TERMINAL.say(words)
    return 0


def _told(printer, token: CancelToken, act: str, path: Path, run: Callable, *also):
    """What `run()` gives; None where it ended otherwise and the printer has
    said it: cancelled, or why it failed (node_backup.said_failure). `also`:
    what else ends it with words of its own."""
    try:
        return run()
    except (*nb.FAILURES, *also) as e:
        if isinstance(e, nb.Cancelled) or token.event.is_set():
            printer.cancelled()
        else:
            printer.failed(nb.said_failure(e, act, path))
        return None


def _cmd_inspect(args) -> int:
    info = nb.inspect_file(Path(args.file),
                           held_seeds("open the backup") if args.manifest else None)
    print(json.dumps(info, indent=2, default=str))
    return 0


def _other_sessions(target: nb.PgTarget) -> int:
    conn = target.connect(target.maintenance_db, admin=True)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = %s "
                        "AND pid <> pg_backend_pid()", (target.dbname,))
            return int(cur.fetchone()[0])
    finally:
        conn.close()


def _cmd_restore(args) -> int:
    path = Path(args.file)
    target = pg_target(args.db)
    seeds = held_seeds("restore")
    printer = HumanProgress()
    with open(path, "rb") as fp:
        reader = nb.BackupReader(fp)
        reader.unlock_with_seeds(seeds)
        manifest = reader.read_manifest()
        db = manifest["database"]
        print(f"backup of {manifest['node']['username']} ({manifest['node']['pubkey'][:16]}…) "
              f"from {manifest['created_at']}, PostgreSQL {db['server_version']}, "
              f"{len(db['tables'])} tables, {sum(db['tables'].values()):,} rows")
        nb.check_compatible(manifest)
        others = _other_sessions(target)
        if others and not args.yes:
            sys.exit(f"{others} other session(s) are connected to {target.dbname} — stop the "
                     "backend first, or pass --yes to terminate them")
        if not args.yes:
            answer = input(f"Restore into {target.dbname} on {target.host}:{target.port}? [y/N] ")
            if answer.strip().lower() != "y":
                return 1
        identity: Dict[str, bytes] = {}
        d, filled = identity_dir(), {}

        def fill_identity() -> None:
            if d is not None:
                filled.update(nb.write_identity(d, identity, backup_key=reader.node["pubkey"],
                                                live_key=nb.seed_pubkey(seeds[0])))
        result = nb.restore_database(reader, target, manifest=manifest, replace=args.replace,
                                     progress=printer, file_size=path.stat().st_size,
                                     identity_sink=identity.__setitem__, before_swap=fill_identity,
                                     machine=this_machine())
    TERMINAL.say(f"restored {result['database']} in {nb.said_duration(result['elapsed'])}; "
                 f"{result['migrations_applied']} newer migration(s) applied"
                 + (f"; previous database kept as {result['previous']}" if result["previous"] else ""))
    for line in result["fit"]["notes"]:
        print(line)
    if filled and (filled["files"] or filled["retired_added"]):
        print(f"identity folder {d}: {len(filled['files'])} document(s) and "
              f"{filled['retired_added']} retired identity record(s) added from the backup")
    return 0


def _share_exporter() -> tuple:
    """(exporter dict, sign function) — this node's account key names the
    file's packer; without an account there is nothing to sign with."""
    from p2p_identity import load_signing_key
    ident = node()
    key = load_signing_key(settings)
    if ident is None or key is None:
        raise nb.Refused("this node has no account — an export must be signed by one")
    return {"pubkey": ident["pubkey"], "username": ident["username"]}, key.sign


def _cmd_export(args) -> int:
    import share
    printer = JsonProgress() if args.progress_json else HumanProgress()
    token = CancelToken()
    out = Path(args.out) if args.out else Path(settings.export_dir)

    def count() -> dict:
        conn = pg_target().connect()
        try:
            return share.scope_counts(conn)
        finally:
            conn.close()

    def export() -> dict:
        exporter, sign = _share_exporter()
        conn = pg_target().connect()
        try:
            return share.export_file(
                conn, out, kind="artists" if args.artist else "albums" if args.album else args.scope,
                exporter=exporter, sign=sign, artists=args.artist, albums=args.album,
                app=build_identity(), progress=printer, cancel=token.event)
        finally:
            conn.close()
    if args.plan:
        scopes = _told(printer, token, "written", out, count)
        if scopes is None:
            return 1
        if args.progress_json:
            printer._emit({"phase": "plan", "scopes": scopes, "export_dir": settings.export_dir})
        else:
            print(f"albums with audio analysis here: {scopes['analysed']:,}; owned or listened "
                  f"to: {scopes['engaged']:,}; owned: {scopes['owned']:,}; exports go to "
                  f"{settings.export_dir}")
        return 0
    if args.cancel_on_stdin:
        watch_stdin_for_cancel(token)
    result = _told(printer, token, "written", out, export, share.ShareError)
    if result is None:
        return 1
    summ = result["summary"]
    if args.progress_json:
        printer._emit({"phase": "done", "path": str(result["path"]), "name": result["path"].name,
                       "size": result["size"], "summary": summ})
    else:
        TERMINAL.end()
        print(f"{result['path']}  {result['size']:,} bytes  {summ['albums']:,} albums, "
              f"{summ['tracks']:,} tracks, {summ['analysed_tracks']:,} with audio analysis")
    return 0


def _cmd_import(args) -> int:
    import share
    printer = JsonProgress() if args.progress_json else HumanProgress()
    token = CancelToken()
    if args.cancel_on_stdin:
        watch_stdin_for_cancel(token)
    path = Path(args.file)
    dsn = settings.database_url

    def read() -> dict:
        if args.dry_run:
            return share.plan_import(path, dsn, progress=printer)
        return share.apply_import(path, dsn, confirmed=args.yes, existing_only=args.existing_only,
                                  progress=printer, cancel=token.event)
    plan = _told(printer, token, "read", path, read, share.ShareError)
    if plan is None:
        return 1
    ex, summ = plan["header"]["exporter"], plan["summary"]
    if args.progress_json:
        printer._emit({"phase": "done" if not args.dry_run else "plan",
                       "exporter": {"username": ex.get("username"), "pubkey": ex.get("pubkey"),
                                    "created_at": ex.get("created_at")},
                       "summary": summ, "budget": plan["budget"],
                       "needs_confirm": plan["needs_confirm"],
                       "phantom_layer_off": plan["phantom_layer_off"],
                       "existing": plan["existing"], "named": plan["named"],
                       "left_out": plan["left_out"],
                       "existing_only": plan.get("existing_only", False),
                       "imported": plan.get("imported")})
    else:
        ex_, nm = plan["existing"], plan["named"]
        TERMINAL.end()
        print(f"packed by {ex.get('username')} ({str(ex.get('pubkey'))[:16]}…) on "
              f"{str(ex.get('created_at'))[:10]}: {summ['albums']:,} albums, {summ['tracks']:,} "
              f"tracks, {summ['analysed_tracks']:,} with analysis (carry budget {plan['budget']:,})")
        print(f"already here: {ex_['artists']:,}/{nm['artists']:,} artists, "
              f"{ex_['albums']:,}/{nm['albums']:,} albums, {ex_['tracks']:,}/{nm['tracks']:,} tracks")
        if plan["left_out"]:
            words = left_out_words(plan["left_out"])
            print(words[0].lower() + words[1:])
        if args.dry_run:
            print("needs confirmation" if plan["needs_confirm"] else "ready to import")
        else:
            # Counts per category as the gate reports them: new rows for the
            # analysis categories, records passed through for enrichment
            # (its upserts keep whatever local precedence says).
            print("through the gate: " + ", ".join(f"{k} {v:,}" for k, v in sorted(plan["imported"].items()))
                  if plan["imported"] else "through the gate: nothing")
    return 0


MERGE_LABELS = (("listens", "listens"), ("sessions", "listening sessions"),
                ("sessions_grown", "listening sessions continued on the other machine"), ("friends", "friends"),
                ("rights", "friend rights"), ("messages", "messages"), ("chats", "AI chats"),
                ("chat_messages", "chat messages"), ("gear", "gear"), ("pair_notes", "gear pair notes"),
                ("tokens", "invite tokens"), ("identities", "identities"), ("bans", "bans"),
                ("settings", "settings"), ("profile", "profile fields"), ("rotations", "rotation records"),
                ("demo_plays", "demo plays"), ("witness", "witness records"),
                ("withheld", "withheld records"))


def _cmd_merge(args) -> int:
    import life_merge
    from desktop.node_identity import previous_identities
    path = Path(args.file)
    printer = JsonProgress() if args.progress_json else HumanProgress()
    token = CancelToken()
    if args.cancel_on_stdin:
        watch_stdin_for_cancel(token)
    idir = identity_dir()
    previous = [str(e.get("public_key_hex", "")) for e in previous_identities(idir)] if idir else []
    result = _told(printer, token, "read", path, lambda: life_merge.merge_backup(
        path, target=pg_target(), seeds=held_seeds("merge"), previous=previous,
        identity_dir=idir, progress=printer, cancel=token.event, dry_run=args.dry_run))
    if result is None:
        return 1
    manifest = result["manifest"]
    if args.progress_json:
        printer._emit({"phase": "plan" if args.dry_run else "done",
                       "merged": result["merged"], "waiting": result["waiting"],
                       "backup": {"username": manifest["node"]["username"],
                                  "pubkey": manifest["node"]["pubkey"],
                                  "created_at": manifest["created_at"]}})
    else:
        got = result["merged"]
        parts = [f"{got[k]:,} {label}" for k, label in MERGE_LABELS if got.get(k)]
        TERMINAL.end()
        print(f"backup of {manifest['node']['username']} from {manifest['created_at'][:10]}: "
              + (("would add " if args.dry_run else "added ") + ", ".join(parts) if parts
                 else "nothing new here"))
        w = result["waiting"]
        if w.get("listens") or w.get("sessions"):
            print(f"waiting for tracks this node does not know yet: {w.get('listens', 0):,} listens "
                  f"({w.get('tracks', 0):,} tracks), {w.get('sessions', 0):,} sessions — merge again "
                  "after they arrive (sync, or a share import)")
        if w.get("withheld"):
            print(f"{w['withheld']:,} withheld records name tracks this node does not know yet: merge again "
                  "after they arrive, and this node withholds them too")
    return 0


def _cmd_selftest(args) -> int:
    ident = node() or {"username": "selftest"}
    ok = nb.selftest(pg_target(), test_db=args.db, identity_dir=identity_dir(),
                     username=ident["username"],
                     out_dir=Path(args.out) if args.out else None, keep=args.keep)
    return 0 if ok else 1


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="backup", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create", help="write a backup of this node, keyed on its own key")
    c.add_argument("--out", help="directory (default: the node's backup dir)")
    c.add_argument("--now", action="store_true",
                   help="a person's own backup: made at once, beside the music (without it the backup "
                        "waits while HQPlayer plays on this machine, as the weekly task does)")
    c.add_argument("--progress-json", action="store_true",
                   help="one JSON object per line on stdout instead of the terminal counter")
    c.add_argument("--cancel-on-stdin", action="store_true",
                   help="a `cancel` line (or EOF) on stdin cancels the job")
    i = sub.add_parser("inspect", help="show what a backup holds")
    i.add_argument("file")
    i.add_argument("--manifest", action="store_true",
                   help="open it with this node's keys and show its manifest too")
    r = sub.add_parser("restore",
                       help="rebuild a database from a backup of this node's identity "
                            "(stop the backend first)")
    r.add_argument("file")
    r.add_argument("--db", help="target database (default: the node's)")
    r.add_argument("--replace", action="store_true",
                   help="replace a database that holds own data (kept as <db>__previous)")
    r.add_argument("--yes", action="store_true", help="no questions; terminate other sessions")
    x = sub.add_parser("export", help="write a share export for another collector")
    x.add_argument("--scope", choices=("analysed", "engaged", "owned"), default="engaged",
                   help="every album with sealed audio analysis here / albums you own or "
                        "listened to (default) / only own")
    x.add_argument("--artist", action="append", metavar="NAME",
                   help="export this artist's albums instead (repeatable)")
    x.add_argument("--album", action="append", metavar="UUID",
                   help="export this album instead (repeatable)")
    x.add_argument("--out", help="directory (default: the node's export dir, EXPORT_DIR)")
    x.add_argument("--plan", action="store_true",
                   help="count the albums each broad scope covers here; export nothing")
    x.add_argument("--progress-json", action="store_true")
    x.add_argument("--cancel-on-stdin", action="store_true")
    m = sub.add_parser("import", help="merge another collector's export through the gate")
    m.add_argument("file")
    m.add_argument("--dry-run", action="store_true", help="verify and describe, apply nothing")
    m.add_argument("--yes", action="store_true", help="import even above the carry budget")
    m.add_argument("--existing-only", action="store_true",
                   help="enrich only artists, albums and tracks already here; create none")
    m.add_argument("--progress-json", action="store_true")
    m.add_argument("--cancel-on-stdin", action="store_true")
    g = sub.add_parser("merge",
                       help="union my own life data (listens, friends, chats, gear…) from a backup "
                            "of this account made elsewhere; nothing here is replaced")
    g.add_argument("file")
    g.add_argument("--dry-run", action="store_true", help="count what would be added, change nothing")
    g.add_argument("--progress-json", action="store_true")
    g.add_argument("--cancel-on-stdin", action="store_true")
    s = sub.add_parser("selftest", help="dump → restore into a test database → compare counts")
    s.add_argument("--db", default="music_ai_test")
    s.add_argument("--out", help="where the temporary backup file goes")
    s.add_argument("--keep", action="store_true", help="keep the test database and the file")
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    # This process holds the node's seed and the database's login: no other
    # process of its user reads either, and pg_dump and pg_restore, started
    # after, inherit no credential of the environment
    from serving import hold_secrets
    hold_secrets()
    said = logging.StreamHandler()
    said.addFilter(TERMINAL.before_log)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s", handlers=[said])
    # A Windows console on a legacy code page cannot encode the arrows and
    # ellipses in the help and progress text; a hand-run CLI must not die on
    # its own output (the launcher's child runs with PYTHONUTF8=1 anyway).
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    args = parser().parse_args(argv)
    try:
        return {"create": _cmd_create, "inspect": _cmd_inspect,
                "restore": _cmd_restore, "selftest": _cmd_selftest,
                "export": _cmd_export, "import": _cmd_import,
                "merge": _cmd_merge}[args.cmd](args)
    except nb.FAILURES as e:        # of the commands with no printer: inspect, restore, selftest
        TERMINAL.end()
        act, path = ("read", args.file) if "file" in args else ("written", args.out or backup_dir())
        sys.exit(f"error: {nb.said_failure(e, act, Path(path))}")


if __name__ == "__main__":
    sys.exit(main())
