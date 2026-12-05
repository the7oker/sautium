"""A Docker node's sharing switch is read from memory by everything that
asks it — the peer routes and /health, the walk, the slice cycles, the DHT,
the LAN beacon — never from the database (B-44): the peer routes and /health
run on the loop the Web UI shares, where a read stalled the loop on a slow
database and failed closed whenever a Web UI burst held the pool. The pair in
memory is read at the start, by the settings route after the commit that
writes a switch and sends its event, and at every NOTIFY sautium_sharing and
every (re)connect of its listener, on the chat lane — a read there that fails
is made again on a connection made again (db_pool.Listener's notify_sweeps);
a merge of the owner's own backup sends that NOTIFY at its commit. Closed
until the first read; both keys in one statement; one read at a time, so a
read that saw the switch before a move never lands after one that saw it; a
read that fails moves nothing. On a real PostgreSQL built from the
migrations where the database is read; skipped without one."""

import asyncio
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest

REPO = Path(__file__).resolve().parent.parent
BACKEND = REPO / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

pytest.importorskip("fastapi")
from fastapi import HTTPException  # noqa: E402

from routers import settings as settings_router  # noqa: E402
from routers import sync  # noqa: E402


def test_the_switch_is_closed_until_its_first_read():
    assert (sync.sharing_enabled(), sync.serving_enabled()) == (False, False)
    with pytest.raises(HTTPException) as refused:
        sync._require_sharing()
    assert refused.value.status_code == 403


def test_no_reader_of_the_switch_reads_the_database(monkeypatch):
    """Read once, then asked by every reader while the database answers
    nothing — the Web UI's burst holding the pool, a stalled server: the
    peer routes, /health and the requesters answer from memory."""
    import psycopg2.pool

    import p2p_app
    monkeypatch.setattr(sync, "_read_switches", lambda: (True, True))
    sync.sharing_changed()

    def held(*_args):
        raise psycopg2.pool.PoolError("connection pool exhausted")
    monkeypatch.setattr(sync, "_read_switches", held)
    monkeypatch.setattr(settings_router, "_read", held)

    async def counts():
        return {}
    monkeypatch.setattr(p2p_app, "_counts", counts)
    monkeypatch.setattr(p2p_app, "node_pubkey_hex", lambda: "cd" * 32)
    monkeypatch.setattr(p2p_app, "carry_queries", SimpleNamespace(holdings_summary=lambda: None))
    import p2p_identity
    monkeypatch.setattr(p2p_identity, "served_certificate", lambda settings: None)
    for _ in range(100):
        sync._require_sharing()
        assert (sync.sharing_enabled(), sync.serving_enabled()) == (True, True)
    assert asyncio.run(p2p_app.health())["sharing"] is True


class _Witnessed:
    """The switch's lock, saying when the second reader has come to it."""

    def __init__(self, second: threading.Event):
        self._lock = threading.Lock()
        self._second = second

    def __enter__(self):
        if threading.current_thread().name == "second-reader":
            self._second.set()
        self._lock.acquire()

    def __exit__(self, *exc):
        self._lock.release()


def test_a_read_that_saw_the_switch_before_a_move_never_lands_after_one_that_saw_it(monkeypatch):
    """The listener's read begun before the owner's move, the route's after
    it: the second waits for the first to be applied, and the move stays."""
    first_in, second_came, release = threading.Event(), threading.Event(), threading.Event()
    seen = []

    def read():
        mine = threading.current_thread().name
        seen.append(f"{mine} in")
        if mine == "first-reader":
            first_in.set()
            assert release.wait(10)
            answer = (True, True)                       # before the move
        else:
            answer = (False, False)                     # after it
        seen.append(f"{mine} out")
        return answer
    monkeypatch.setattr(sync, "_switches_lock", _Witnessed(second_came))
    monkeypatch.setattr(sync, "_read_switches", read)
    told = []
    sync.sharing_hooks.append(lambda: told.append(sync.serving_enabled()))
    first = threading.Thread(target=sync.sharing_changed, name="first-reader")
    second = threading.Thread(target=sync.sharing_changed, name="second-reader")
    first.start()
    assert first_in.wait(10)
    second.start()
    assert second_came.wait(10)
    release.set()
    first.join(10)
    second.join(10)
    assert seen == ["first-reader in", "first-reader out", "second-reader in", "second-reader out"]
    assert (sync.sharing_enabled(), sync.serving_enabled()) == (False, False)
    assert told == [True, False]


def test_a_read_that_fails_moves_nothing_and_is_said(monkeypatch):
    import psycopg2
    monkeypatch.setattr(sync, "_read_switches", lambda: (True, True))
    sync.sharing_changed()
    told = []
    sync.sharing_hooks.append(lambda: told.append(sync.serving_enabled()))

    def stale():
        raise psycopg2.OperationalError("server closed the connection unexpectedly")
    monkeypatch.setattr(sync, "_read_switches", stale)
    with pytest.raises(psycopg2.OperationalError):
        sync.sharing_changed()
    assert (sync.sharing_enabled(), sync.serving_enabled()) == (True, True)
    assert told == []


def test_a_move_tells_the_hooks_once(monkeypatch):
    held = {"sync.p2p_enabled": True, "sync.pass_on": True}
    monkeypatch.setattr(sync, "_read_switches", lambda: (held["sync.p2p_enabled"], held["sync.pass_on"]))
    told = []
    sync.sharing_hooks.append(lambda: told.append(sync.serving_enabled()))
    sync.sharing_changed()
    sync.sharing_changed()                              # read again, nothing moved
    held["sync.pass_on"] = False
    sync.sharing_changed()
    assert told == [True, False]


@pytest.fixture
def node(scratch_dsn, monkeypatch):
    """config.settings and every pool of db_pool on the scratch database —
    the lanes' pools made afresh on it —, its settings emptied; yields an
    autocommit connection."""
    import psycopg2

    import db_pool
    from config import settings
    url = urlparse(scratch_dsn)
    for key, value in dict(postgres_host=url.hostname, postgres_port=url.port,
                           postgres_user=url.username, postgres_password=url.password,
                           postgres_db=url.path.lstrip("/")).items():
        monkeypatch.setattr(settings, key, value)
    assert settings.database_url == scratch_dsn
    db_pool.close_pool()
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("DELETE FROM user_settings")
    yield conn
    conn.close()
    db_pool.close_pool()


def test_both_switches_are_read_in_one_statement_with_their_defaults(node):
    assert sync._read_switches() == (True, True)
    with node.cursor() as cur:
        cur.execute("INSERT INTO user_settings (key, value) VALUES ('sync.pass_on', 'false')")
    assert sync._read_switches() == (True, False)
    with node.cursor() as cur:
        cur.execute("INSERT INTO user_settings (key, value) VALUES ('sync.p2p_enabled', 'false')")
    assert sync._read_switches() == (False, False)


def test_the_listener_reads_the_switch_on_the_chat_lane_at_its_connect_and_at_every_notify(node):
    """A write made while nothing listened is read at the connect; one from
    another process — a merge — at its NOTIFY; both on the chat lane, a pool
    no Web UI burst holds."""
    moved = threading.Event()
    lanes = []

    def told():
        lanes.append(threading.current_thread().name)
        moved.set()
    sync.sharing_changed()                              # the start's read: on
    assert sync.serving_enabled()
    sync.sharing_hooks.append(told)
    with node.cursor() as cur:
        cur.execute("INSERT INTO user_settings (key, value) VALUES ('sync.pass_on', 'false')")
    sync.start_sharing_listener()
    try:
        assert moved.wait(10), "the connect's read never came"
        assert (sync.sharing_enabled(), sync.serving_enabled()) == (True, False)
        moved.clear()
        with node.cursor() as cur:
            cur.execute("UPDATE user_settings SET value = 'true' WHERE key = 'sync.pass_on'")
            cur.execute("NOTIFY sautium_sharing")
        assert moved.wait(10), "the NOTIFY's read never came"
        assert (sync.sharing_enabled(), sync.serving_enabled()) == (True, True)
    finally:
        sync.stop_sharing_listener()
    assert len(lanes) == 2 and all(name.startswith("chat-lane") for name in lanes), lanes


def test_a_notify_s_read_that_fails_is_made_again(node, monkeypatch):
    """The chat lane's connection stale when the NOTIFY comes: the read
    fails, and the listener's connection made again reads the move."""
    import psycopg2

    import db_pool
    monkeypatch.setattr(db_pool.Listener, "RETRY_S", 0.1)
    read = sync._read_switches
    armed, failed = threading.Event(), []

    def once_stale():
        if threading.current_thread().name.startswith("chat-lane") and armed.is_set() and not failed:
            failed.append(True)
            raise psycopg2.OperationalError("server closed the connection unexpectedly")
        return read()
    monkeypatch.setattr(sync, "_read_switches", once_stale)
    told = threading.Event()
    sync.sharing_hooks.append(told.set)
    sync.start_sharing_listener()
    try:
        assert told.wait(10), "the connect's read never came"
        told.clear()
        armed.set()
        with node.cursor() as cur:
            cur.execute("INSERT INTO user_settings (key, value) VALUES ('sync.p2p_enabled', 'false')")
            cur.execute("NOTIFY sautium_sharing")
        assert told.wait(10), "the move was not read again"
    finally:
        sync.stop_sharing_listener()
    assert failed == [True]
    assert (sync.sharing_enabled(), sync.serving_enabled()) == (False, False)


def test_the_route_reads_the_move_before_it_answers(node):
    settings_router.put_sync_prefs(settings_router.SyncPrefs(p2p_enabled=True))
    assert sync.serving_enabled()
    settings_router.put_sync_prefs(settings_router.SyncPrefs(pass_on=False))
    assert sync.sharing_enabled() and not sync.serving_enabled()
    settings_router.put_sync_prefs(settings_router.SyncPrefs(p2p_enabled=False))
    assert (sync.sharing_enabled(), sync.serving_enabled()) == (False, False)


def test_the_route_keeps_no_write_of_a_switch_without_its_event(node, monkeypatch):
    """The event fails after both writes: neither is kept, and the switch in
    memory is the database's — a write kept unheard would leave every
    follower of the switch on what it said before."""
    import psycopg2

    import db_pool
    sync.sharing_changed()
    real = db_pool.transaction

    class _NoEvent:
        def __init__(self, cur):
            self._cur = cur

        def execute(self, sql, params=None):
            if sql.startswith("NOTIFY"):
                raise psycopg2.OperationalError("server closed the connection unexpectedly")
            return self._cur.execute(sql, params)

    @contextmanager
    def no_event():
        with real() as cur:
            yield _NoEvent(cur)
    monkeypatch.setattr(settings_router, "transaction", no_event)
    with pytest.raises(psycopg2.OperationalError):
        settings_router.put_sync_prefs(settings_router.SyncPrefs(p2p_enabled=False, pass_on=False))
    with node.cursor() as cur:
        cur.execute("SELECT key FROM user_settings WHERE key LIKE 'sync.%%'")
        assert cur.fetchall() == []
    assert (sync.sharing_enabled(), sync.serving_enabled()) == (True, True)
