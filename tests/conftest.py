"""Shared setup for the test tree.

The suite runs inside the backend container — the node's own environment,
its database named in POSTGRES_DB — and nothing here may reach that
database. A test that needs PostgreSQL takes `scratch_dsn` (a throwaway
database built from the migrations for its module) or builds its own, and
points db_pool and the SQLAlchemy sessions at it. Everything that connects
through config.settings instead lands in this session's database, created
empty before collection and dropped at the end: modules that read the
database at import still import (mb_backend takes an absent mb_artist for
"no dump", the same answer on every node), while anything that writes there
— a timer that outlives its test, a pool re-created lazily after a fixture
closed its scratch one — fails on the missing table instead of writing the
node's catalog. On 2026-10-09 a leaked queue persist overwrote the node's
player.queue, and the backend's next start crash-looped on it.

HQPlayer's folder on this machine (HQPLAYER_DATA_DIR) is the run's own, empty
and removed at the end, for the same reason: the diagnostics, the rate check
and the benchmark read HQPlayer's settings.xml and its log there, and a test
that needs either writes its own.

Two real nodes syncing are tested here in one process: the launcher's sync
server and the Docker peer surface, each served over TLS bound to its own key
on a database of its own, each node's walk pulling from the other and
carrying to it (test_two_node_sync.py, which says what the one process
shares between them). Between machines it is the two-node checks (launcher
stand <-> Docker) and the `--selftest` CLIs.

Run from the repo root: `python -m pytest tests/`.
"""

import os
import shutil
import socket
import sys
import tempfile
import threading
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# One module under both of its names. pytest loads this file as `conftest`;
# a test that writes `from tests.conftest import …` would run it a second
# time as another module — a second HQPlayer folder named in the environment
# over the first, so config.settings read one or the other by which of the
# process's files imported first (test_node_database_guard, red in a block
# of files and green alone).
sys.modules.setdefault("tests.conftest", sys.modules[__name__])

PG = dict(host=os.environ.get("SAUTIUM_TEST_PGHOST", "postgres"),
          port=int(os.environ.get("SAUTIUM_TEST_PGPORT", "5432")),
          user=os.environ.get("SAUTIUM_TEST_PGUSER", "musicai"),
          password=os.environ.get("SAUTIUM_TEST_PGPASSWORD", "supervisor"))
# Named per run when two runs share a cluster (a worktree beside the
# checkout). A module that builds a database of its own names it itself:
# two runs keep apart only while they run different ones of those.
SESSION_DATABASE = os.environ.get("SAUTIUM_TEST_PGDATABASE", "sautium_pytest_session")
# The run drops it and makes it afresh: never a database of the node's own
if not SESSION_DATABASE.startswith("sautium_pytest"):
    raise pytest.UsageError(f"SAUTIUM_TEST_PGDATABASE names {SESSION_DATABASE!r}: the run drops "
                            "its session database, so only a sautium_pytest* name is taken")

# Unset, HQPlayer's folder is the platform's own (~/.hqplayer on macOS): a
# machine with HQPlayer Desktop beside the checkout had its real settings and
# log decide what tests expect from nothing.
HQPLAYER_DIR = tempfile.mkdtemp(prefix="sautium-test-hqplayer-")

# Before any backend module builds config.settings.
os.environ.update(POSTGRES_HOST=PG["host"], POSTGRES_PORT=str(PG["port"]),
                  POSTGRES_USER=PG["user"], POSTGRES_PASSWORD=PG["password"],
                  POSTGRES_DB=SESSION_DATABASE, HQPLAYER_DATA_DIR=HQPLAYER_DIR)


def _admin():
    """The cluster's maintenance connection, or None where there is no
    cluster (no psycopg2, no server) — the database tests skip themselves."""
    try:
        import psycopg2
    except ImportError:
        return None
    try:
        conn = psycopg2.connect(dbname="postgres", **PG)
    except psycopg2.OperationalError:
        return None
    conn.autocommit = True
    return conn


def _recreate(name: str, *, create: bool) -> bool:
    admin = _admin()
    if admin is None:
        return False
    from psycopg2 import sql
    database = sql.Identifier(name)   # quoted: the name connects exactly as spelled
    with admin.cursor() as cur:
        cur.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(database))
        if create:
            cur.execute(sql.SQL("CREATE DATABASE {}").format(database))
    admin.close()
    return True


# The assistant's login is a cluster role, so the run makes one of its own,
# named after its session database: a run on a node's own cluster never
# touches the node's login (its password, its settings, its sessions).
ASSISTANT_ROLE = "sautium_assistant_" + SESSION_DATABASE.removeprefix("sautium_")


def pytest_configure(config):
    config.addinivalue_line("markers", "models_switch: the test reads the owner's switch "
                                       '"AI models on this machine" from its own database')
    config.addinivalue_line("markers", "real_key_cost: the product's Argon2 constants, unpatched")
    config.addinivalue_line("markers", "background_share: the test moves a thread into the "
                            "background's share (hardware_profile.into_the_share), in a process of its own")
    config.addinivalue_line("markers", "hqp_watch: the test holds the watch of HQPlayer here "
                                       "(hqp_here.follow) itself")
    config.addinivalue_line("markers", "lastfm_asks: the test lets a shown page or track ask "
                                       "Last.fm (lastfm._ask, ask_for_tracks), its network faked")
    config.addinivalue_line("markers", "lyrics_asks: the test lets the playing track ask LRCLIB "
                                       "for its lyrics (lrclib.ask_later) on its own thread")
    config.addinivalue_line("markers", "kin_asks: the test lets a not-owned artist's opened page ask "
                                       "for its list (artist_kin.ask_page) and waits for it")


@pytest.fixture(autouse=True)
def _models_switch_never_touched(request, monkeypatch):
    """The owner's switch "AI models on this machine" is a row of
    user_settings the hardware profile reads when it is first resolved — on
    a node, after its migrations. A test that resolves the profile with no
    node's database behind it runs as a node whose owner never touched the
    switch; the tests of the switch itself (`pytest.mark.models_switch`)
    read the real row."""
    if request.node.get_closest_marker("models_switch") is not None:
        return
    try:
        import hardware_profile
    except ImportError:
        return                      # a test with no backend on its path resolves no profile
    monkeypatch.setattr(hardware_profile, "models_switch", lambda: True)


@pytest.fixture(autouse=True)
def _threads_keep_their_cpus(request, monkeypatch):
    """A pass's thread moves into the background's share on a node whose
    models run on the CPU — its CPUs halved, its nice 19, numpy's BLAS one
    thread, none of it undone (hardware_profile.into_the_share). In the
    suite's process every thread is the next test's: a pass runs where it
    stands; the share's own tests (`pytest.mark.background_share`) run it in
    a process of their own."""
    if request.node.get_closest_marker("background_share") is not None:
        return
    try:
        import hardware_profile
    except ImportError:
        return
    monkeypatch.setattr(hardware_profile, "into_the_share", lambda profile=None: False)


@pytest.fixture(autouse=True)
def _nothing_stopped_listening(monkeypatch):
    """What stopped listening, as a process records it (db_pool.listen_stopped,
    B-379) and as its launcher told it (db_pool.launcher_stopped, B-390): a
    test starts in a process where nothing did, so a listener one test's
    database left behind lights no line or trail in the next. Read off the
    module loaded. `raising=False`: these tests are proved red on a tree
    from before the record, where every test would otherwise fail here for
    a reason not its own."""
    db_pool = sys.modules.get("db_pool")
    if db_pool is not None:
        monkeypatch.setattr(db_pool, "_stopped", {}, raising=False)
        monkeypatch.setattr(db_pool, "_launcher_stopped", [], raising=False)


@pytest.fixture(autouse=True)
def _supply_unread(monkeypatch):
    """The power supply as a process knows it (hardware_profile._supply: the
    host agent's read, a dip power_watch saw — B-302 (a)): a test starts in
    a process that knows neither, so a dip one test raised does not narrow
    the next one's share. Read off the modules loaded."""
    hardware_profile = sys.modules.get("hardware_profile")
    if hardware_profile is not None:
        monkeypatch.setattr(hardware_profile, "_supply", {"read": None, "dipped": False})
    machine_tier = sys.modules.get("desktop.machine_tier")
    if machine_tier is not None:       # the process's CPUs remembered by a test's into_the_share
        monkeypatch.setattr(machine_tier, "_process_cpus", None)


@pytest.fixture(autouse=True)
def _restores_take_the_servers_settings(monkeypatch):
    """A restore gives its index builds what the machine carries
    (machine_tier.restore_build, node_backup._build_session): on a machine
    of 12 GiB a 2 GB build, asked of the test's PostgreSQL first. A test
    runs as on a machine too small for more, so its restores do not follow
    the memory of whatever machine runs the suite; the tests of that session
    give the machine its row themselves."""
    from desktop import machine_tier
    monkeypatch.setattr(machine_tier, "restore_build", lambda ram_gib: None)


@pytest.fixture(autouse=True)
def _library_figures_uncounted(monkeypatch):
    """The screens' figures are process state (library_counts.Counted),
    counted on whichever database the process reads: a test starts with none
    counted, so its first read counts its own database's — after a count a
    test before it left running ends."""
    library_counts = sys.modules.get("library_counts")
    if library_counts is None:
        return
    for counted in library_counts._counted:
        with counted._cond:
            assert counted._cond.wait_for(lambda: not counted._counting, 30), \
                f"the {counted.name} count a test before left running never ended"
        for name, value in (("_value", None), ("_moved", True), ("_failed", None)):
            monkeypatch.setattr(counted, name, value)


@pytest.fixture(autouse=True)
def _role_decided(monkeypatch):
    """Every process's start decides whether it is the master
    (desktop/p2p/master_node.decide) before anything reads it; a test runs as
    a process that decided it is not. A test of the master's paths decides
    the role itself, a test of the decision starts from none."""
    from desktop.p2p import master_node
    monkeypatch.setattr(master_node, "_role", False)


@pytest.fixture(autouse=True)
def _nothing_plays_here(monkeypatch):
    """Whether HQPlayer plays on this machine is process state (the one
    switch, desktop/p2p/load_meter.listening): a test starts in a process
    where nothing plays, as a node does, and a switch one test set — or
    closed — is not the next one's. The readers take the module's attribute
    at each call, so a fresh switch is every reader's."""
    from desktop.p2p import load_meter
    monkeypatch.setattr(load_meter, "listening", load_meter.Listening())


@pytest.fixture(autouse=True)
def _lastfm_asks_nothing(request, monkeypatch):
    """Last.fm is the network's Worker (backend/lastfm.WORKER_URL), its calls
    the network's monthly quota under its key: no test reaches it. Its
    address is a name that never resolves (RFC 6761's .invalid), so a
    request a test did not fake fails as a node's with no route out does,
    and none leaves. An opened artist or genre page, Now Playing and the
    queue's next item ask Last.fm for what they show (LASTFM-LAZY-1) — off
    the caller's thread, which would outlive the test and write into a
    scratch database already dropped: a test runs with nothing asked; the
    tests of the asks (`pytest.mark.lastfm_asks`) fake the Worker and let
    them through."""
    lastfm = sys.modules.get("lastfm")
    if lastfm is None:
        try:
            import lastfm
        except ImportError:
            return                  # a test with no backend on its path asks nothing
    monkeypatch.setattr(lastfm, "WORKER_URL", "https://lastfm-worker.invalid")
    if request.node.get_closest_marker("lastfm_asks") is not None:
        return
    monkeypatch.setattr(lastfm, "_ask", lambda *a, **kw: None)
    monkeypatch.setattr(lastfm, "ask_for_tracks", lambda track_ids: None)


@pytest.fixture(autouse=True)
def _no_play_asks_for_lyrics(request, monkeypatch):
    """The track that plays asks LRCLIB for its lyrics (lrclib.ask_later,
    LYRICS-2) on a thread of its own that would outlive the test and read a
    scratch database already dropped — or one a fake playback never built. A
    test plays with nothing asked; the tests of the ask
    (`pytest.mark.lyrics_asks`) let it through."""
    if request.node.get_closest_marker("lyrics_asks") is not None:
        return
    try:
        import lrclib
    except ImportError:
        return                      # a test with no backend on its path plays nothing
    monkeypatch.setattr(lrclib, "ask_later", lambda *a, **kw: None)


@pytest.fixture(autouse=True)
def _no_page_asks_for_its_kin(request, monkeypatch):
    """A not-owned artist's opened page asks for its list of similar artists
    (artist_kin.ask_page), computed on a thread of its own that would outlive
    the test and write into a scratch database already dropped. A test opens
    its pages with nothing asked; the tests of the ask (`pytest.mark.kin_asks`)
    let it through and wait for its end."""
    if request.node.get_closest_marker("kin_asks") is not None:
        return
    try:
        import artist_kin
    except ImportError:
        return                      # a test with no backend on its path opens no page
    monkeypatch.setattr(artist_kin, "ask_page", lambda artist_id: False)


@pytest.fixture(autouse=True)
def _hqplayer_here_unwatched(request, monkeypatch):
    """A node whose output is not the HQPlayer it drives on this machine
    watches that HQPlayer's transport on a connection of its own
    (hqp_here.follow, HQP-HERE-1). A test's fake HQPlayer at 127.0.0.1 is
    such an HQPlayer: a test runs with no watch, so a connection it counts
    or a command it reads is its own; the tests of the watch
    (`pytest.mark.hqp_watch`) hold it themselves."""
    if request.node.get_closest_marker("hqp_watch") is not None:
        return
    hqp_here = sys.modules.get("hqp_here")
    if hqp_here is None:
        try:
            import hqp_here
        except ImportError:
            return                  # a test with no backend on its path drives no HQPlayer
    monkeypatch.setattr(hqp_here, "follow", lambda: None)


@pytest.fixture(autouse=True)
def _library_folders_as_read(request, monkeypatch):
    """The library's folders as a process holds them (library_root's rows,
    read once and dropped at each write): a test on a scratch database
    starts with none read — its own rows are read at first use —, and a test
    with no database behind it runs as a node whose table holds no row (the
    folder its .env names is still one: library_root.given)."""
    library_root = sys.modules.get("library_root")
    if library_root is None:
        try:
            import library_root
        except ImportError:
            return                  # a test with no backend on its path reads no folder
    monkeypatch.setattr(library_root, "_rows", None if "scratch_dsn" in request.fixturenames else [])


@pytest.fixture(autouse=True)
def _queue_follows_as_after_the_boot(monkeypatch):
    """Whether the queue follows the scanner's records is process state
    (playback.manager._following: off over the boot's activation, on from
    start_files_listener): a test starts in a process past its start, as a
    module freshly loaded is, and a boot one test ran is not the next one's.
    Read off the modules loaded."""
    manager = sys.modules.get("playback.manager")
    if manager is not None:
        following = threading.Event()
        following.set()
        monkeypatch.setattr(manager, "_following", following)


@pytest.fixture(autouse=True)
def _active_session_unread(monkeypatch):
    """The active listening session as a process knows it (playback.sessions:
    the database's until the process hands a write over, then moved by its
    own hand-overs): a test starts in a process that has handed none, as a
    node starts, and what one test's plays opened is not the next one's. Read
    off the modules loaded — a test that never loaded the sessions holds
    none."""
    sessions = sys.modules.get("playback.sessions")
    if sessions is not None:
        monkeypatch.setattr(sessions, "_current", sessions._AS_STORED)


@pytest.fixture(autouse=True)
def _nothing_heard(monkeypatch):
    """What the play tracker last heard, whether it sounds now and whether
    its stop is open, as a process holds them (playback.tracker): a test
    starts in a process that has heard nothing — what one test's ticks
    sounded settles no stop of the next one's, whose settling writes the
    queue (B-353). Read off the modules loaded."""
    tracker = sys.modules.get("playback.tracker")
    if tracker is not None:
        for name in ("_last_heard", "_sounding", "_heard_open", "_heard_owed"):
            monkeypatch.setattr(tracker, name, None if name in ("_last_heard", "_heard_owed") else False)


@pytest.fixture(autouse=True)
def _sharing_unread(monkeypatch):
    """The sharing switch as a process holds it (routers/sync: read at the
    backend's start, then moved by its event): a test starts in a process
    that has not read it — closed, no hook to tell —, and what one test read
    is not the next one's. Read off the modules loaded: a test that never
    loaded the peer routes holds none."""
    sync = sys.modules.get("routers.sync")
    if sync is not None:
        monkeypatch.setattr(sync, "_switches_read", None)
        monkeypatch.setattr(sync, "sharing_hooks", [])


@pytest.fixture(autouse=True)
def _no_look_left_over():
    """What the play path's latest look observed of single files is process
    state (playback.substitute.observe), as a node's is: a test starts with
    none, as a process does. Read off the modules loaded — a test that never
    loaded the play path has none."""
    yield
    substitute = sys.modules.get("playback.substitute")
    if substitute is not None:
        substitute.observe(())


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item):
    """The play tracker's writer of finished listens is process state
    (playback.tracker: one thread while a listen waits for its write): what
    a test's ticks ended is written as its body ends — before any of its
    fixtures is torn down, so through the database or the write the test
    put in place, never into a later test's. A test that failed says its
    own failure."""
    def written() -> bool:
        tracker = sys.modules.get("playback.tracker")
        return tracker is None or tracker.written(10)
    try:
        result = yield
    except BaseException:
        written()
        _no_queue_write_left()
        raise
    assert written(), "a listen the test ended was still being written 10 s after its end"
    _no_queue_write_left()
    return result


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item, nextitem):
    """The stored queue's write a fixture's teardown armed (an output let go
    mid-play) goes with the test, as the body's does (_no_queue_write_left)."""
    try:
        return (yield)
    finally:
        _no_queue_write_left()


def _no_queue_write_left() -> None:
    """The stored queue's debounced write (PlaybackManager._schedule_persist:
    a timer a queue edit or a settled stop arms, B-353) is process state: one
    a test armed is cancelled as the test ends — one already writing is
    waited for — never written a second later into the database a later test
    put in place (2026-10-09: the node's own). A test that reads the stored
    queue writes it first (persist_owed)."""
    manager = sys.modules.get("playback.manager")
    if manager is None:
        return
    for t in threading.enumerate():
        if (isinstance(t, threading.Timer)
                and getattr(t.function, "__func__", None) is manager.PlaybackManager._persist_queue):
            t.cancel()
            # One still starting (another thread in its start(), listed before
            # it runs) cannot be joined — and, cancelled, never writes (B-526)
            if t.is_alive():
                t.join(10)


@pytest.fixture(autouse=True)
def _no_listen_left_to_write(monkeypatch):
    """And what a test's teardown ended (an output stopped at a fixture's
    end) is written before the test's patches are undone — never by the
    real write, into a later test's database. `monkeypatch` is asked for
    its order alone."""
    yield
    tracker = sys.modules.get("playback.tracker")
    if tracker is not None:
        assert tracker.written(10), "a listen the test's teardown ended was still being written"


@pytest.fixture(autouse=True, scope="module")
def _folders_looked_at_are_a_files_own():
    """What the scanner recorded of each folder (scanner.gone_prefixes) is
    process state too, and a test file's own: the next file starts with no
    folder looked at, as it does run alone. A folder one file left "not
    answering" made a later file's queue read its file slots' ways in from a
    database that file never set up (test_queue_substitutes, red in a block
    of files). A folder's worker ends as it does when its folder leaves the
    library. Within a file the record stays, as in a process."""
    yield
    scanner = sys.modules.get("scanner")
    if scanner is None:
        return
    with scanner._looks_lock:
        looks = list(scanner._looks.values())
        scanner._looks.clear()
    for look in looks:
        with look.cond:
            look.dropped = True
            look.cond.notify_all()


class _PoolSwappedUnderItsLock(type(sys)):
    """db_pool as a test swaps its pool: `db_pool._pool = …` — every
    fixture's monkeypatch, and its undo — waits for the pool's own lock.
    db_pool._get_pool makes the pool under that lock when it finds none, and
    a thread that outlived its test may be inside it, opening the session's
    connections, at the moment the next test's fixture puts its scratch pool
    in place: without the lock the thread's pool then replaced the fixture's,
    and the test read the session's empty database (`relation "user_settings"
    does not exist`, once in thirty runs of a block).

    The cover, listen and health lanes follow the swap: their own pools would
    be made on the session's database, and what they serve — a cover, a photo,
    the write of a listen, /health — is part of what such a test looks at. A
    test of the lanes apart puts its own `_lane_pools` in place after its pool."""

    _FOLLOW = ("covers", "looks", "listen", "health")

    @property
    def _pool(self):
        return self.__dict__["_pool"]

    @_pool.setter
    def _pool(self, pool):
        lock = self.__dict__["_pool_lock"]
        # Bounded: a pool being made against a host that never answers must
        # not hold a test's end for good — past it the swap goes as it did
        held = lock.acquire(timeout=30)
        if not held:
            import logging
            logging.getLogger(__name__).warning(
                "db_pool's pool swapped without its lock: a pool has been in the making for 30 s")
        try:
            before, lanes = self.__dict__["_pool"], self.__dict__["_lane_pools"]
            self.__dict__["_pool"] = pool
            for lane in self._FOLLOW:
                if pool is not None:
                    lanes[lane] = pool
                elif lanes.get(lane) is before:
                    lanes.pop(lane, None)
        finally:
            if held:
                lock.release()


@pytest.fixture(autouse=True)
def _pool_swapped_under_its_lock():
    """Before a test's own fixtures: the pool module, once it is loaded,
    takes every swap of its pool under the pool's lock. Read off the modules
    loaded — a thread can only be making a pool in a module some test
    loaded before."""
    db_pool = sys.modules.get("db_pool")
    if db_pool is not None and type(db_pool) is not _PoolSwappedUnderItsLock:
        db_pool.__class__ = _PoolSwappedUnderItsLock


def pytest_sessionstart(session):
    if not _recreate(SESSION_DATABASE, create=True):
        return
    # A node's setup makes the login before any database work
    # (desktop/db_init.ensure_assistant_role); the code that grants to it (the
    # migration runner, the LB loader's swap) expects it. Every caller reads
    # db_init.ASSISTANT_ROLE when it runs.
    from desktop import db_init
    db_init.ASSISTANT_ROLE = ASSISTANT_ROLE
    admin = _admin()
    with admin.cursor() as cur:
        db_init.ensure_assistant_role(cur, PG["password"])
    admin.close()


def pytest_sessionfinish(session, exitstatus):
    try:
        if _recreate(SESSION_DATABASE, create=False):
            # Its grants went with the scratch databases and the session's own;
            # a scratch database a killed run left behind still holds some, and
            # the drop then fails, naming it.
            admin = _admin()
            with admin.cursor() as cur:
                cur.execute(f'DROP ROLE IF EXISTS "{ASSISTANT_ROLE}"')
            admin.close()
    finally:
        shutil.rmtree(HQPLAYER_DIR)


@pytest.fixture(scope="module")
def scratch_dsn(request):
    """A throwaway database built from the migrations for the requesting
    module, dropped when the module is done."""
    name = "sautium_test_" + request.module.__name__.rsplit(".", 1)[-1].removeprefix("test_")
    if not _recreate(name, create=True):
        pytest.skip("no PostgreSQL for a scratch database")
    import psycopg2
    from desktop import db_init
    conn = psycopg2.connect(dbname=name, **PG)
    db_init.apply_migrations(conn)
    conn.commit()
    conn.close()
    yield f"postgresql://{PG['user']}:{PG['password']}@{PG['host']}:{PG['port']}/{name}"
    _recreate(name, create=False)


@pytest.fixture(autouse=True)
def cheap_key_cost(request, monkeypatch):
    """Every test derives at a cost of a few milliseconds: the product's
    t=8000 over 128 MiB is minutes a key (desktop/node_identity), and the
    sign-in hash a second. One module holds the constants every road reads
    (node_identity: the key, the sign-in hash, identity_birth's estimate), so
    patching it covers both runtimes; the password estimate keeps the
    product's rate. A test that reads the product's own
    values asks for them by `@pytest.mark.real_key_cost`."""
    if request.node.get_closest_marker("real_key_cost"):
        return
    from desktop import node_identity, password_strength
    # The estimate a door holds a password to stays the product's: what the
    # tests pass or refuse is what a node passes or refuses
    rate = password_strength.guesses_per_second()
    monkeypatch.setattr(password_strength, "guesses_per_second", lambda: rate)
    monkeypatch.setattr(node_identity, "ARGON2_TIME_COST", 1)
    monkeypatch.setattr(node_identity, "ARGON2_MEMORY_COST", 8 * 1024)
    monkeypatch.setattr(node_identity, "SIGNIN_TIME_COST", 1)
    monkeypatch.setattr(node_identity, "SIGNIN_MEMORY_COST", 8 * 1024)


def held_port() -> socket.socket:
    """A loopback port for a server that takes its port by number: bound and
    never listening, the caller's until it closes this. A port picked and let
    go is the kernel's to give to any connection made before the server binds
    it — "address already in use" (B-526). A server that binds with
    SO_REUSEADDR, as asyncio's and http.server's do on Linux and macOS, takes
    it beside this one."""
    held = socket.socket()
    held.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    held.bind(("127.0.0.1", 0))
    return held


@pytest.fixture
def births(monkeypatch):
    """The account key's worker (device_auth._start_birth), held: each start
    recorded ({username, password, purpose, done}) and ended by the test —
    `births.finish()` derives the last start's seed and runs its end in the
    test's own thread; a start while one is unfinished is refused, as the
    worker refuses it."""
    import device_auth
    from desktop import node_identity

    class Started(list):
        def finish(self, i=-1):
            birth = self[i]
            birth["finished"] = True
            birth["done"](node_identity.derive_seed(birth["username"], birth["password"]))

    started = Started()

    def start(username, password, purpose, done):
        if any(not b.get("finished") for b in started):
            return False
        started.append({"username": username, "password": password, "purpose": purpose,
                        "done": done})
        return True

    monkeypatch.setattr(device_auth, "_start_birth", start)
    return started


@pytest.fixture
def peer_app_in_process(monkeypatch):
    """The Docker peer surface's app called in-process (a TestClient, the
    ASGI app awaited), no server around it: its contact log keeps a test's
    rows in memory and has no writer, even where the test enters the app's
    lifespan — that writer (p2p_app._serving) flushes every 5 s through the
    pool, and its stop writes through whatever database is bound then. A
    served surface runs it as a node does (tests/p2p/pinned_peer.
    DockerSurface). -> p2p_app"""
    import p2p_app
    from desktop.p2p.contact_log import ContactLog

    class Kept(ContactLog):
        def start(self):
            pass

        def stop(self, timeout=5.0):
            pass
    monkeypatch.setattr(p2p_app, "_log", Kept(conn_factory=None))
    return p2p_app
