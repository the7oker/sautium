"""A Docker node's sharing switch is read from memory by everything that
asks it — the peer routes and /health, the walk, the slice cycles, the DHT,
the LAN beacon — never from the database (B-44): the peer routes and /health
run on the loop the Web UI shares, where a read stalled the loop on a slow
database and failed closed whenever a Web UI burst held the pool. The pair in
memory is read at the start, at every move of a switch (the settings route,
in its own thread), and at every NOTIFY sautium_sharing and every (re)connect
of its listener, on the chat lane — a read there that fails is made again on
a connection made again (db_pool.Listener's notify_sweeps); a merge of the
owner's own backup sends that NOTIFY at its commit. Closed until the first
read; a read begun before another that is kept never puts back what it saw,
and one that fails stops no other. On a real PostgreSQL built from the
migrations where the listener runs; skipped without one."""

import asyncio
import sys
import threading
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


@pytest.fixture(autouse=True)
def unread(monkeypatch):
    """A process that has not read the switch yet."""
    monkeypatch.setattr(sync, "_switches_read", None)
    monkeypatch.setattr(sync, "_switches_begun", 0)
    monkeypatch.setattr(sync, "_switches_kept", 0)
    monkeypatch.setattr(sync, "sharing_hooks", [])


def _stored(**values):
    """settings_router._read over `values` (the switches' defaults besides)."""
    def read(key):
        return values.get(key, settings_router._DEFAULTS.get(key))
    return read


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
    monkeypatch.setattr(settings_router, "_read", _stored())
    sync.sharing_changed()

    def held(key):
        raise psycopg2.pool.PoolError("connection pool exhausted")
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


def test_a_read_begun_before_another_that_is_kept_is_not_kept(monkeypatch):
    stored = {"sync.p2p_enabled": True}
    reads = []

    def read(key):
        reads.append(key)
        if len(reads) == 1:
            stored["sync.p2p_enabled"] = False          # the owner's move lands meanwhile,
            sync.sharing_changed()                      # and its own read is kept
            return True                                 # what the switch said before it
        return stored.get(key, True)
    monkeypatch.setattr(settings_router, "_read", read)
    hooked = []
    sync.sharing_hooks.append(lambda: hooked.append(sync.serving_enabled()))
    sync.sharing_changed()
    assert (sync.sharing_enabled(), sync.serving_enabled()) == (False, False)
    assert reads == ["sync.p2p_enabled", "sync.p2p_enabled", "sync.pass_on", "sync.pass_on"]
    assert hooked == []                                 # closed before, closed after: no move


def test_a_read_that_fails_stops_no_other_from_being_kept(monkeypatch):
    """The route's read failing on the Web UI's pool leaves the listener's,
    begun before it on the chat lane, to be kept: the move is applied all
    the same. A failure moves nothing and is its caller's to say."""
    import psycopg2.pool
    calls = []

    def read(key):
        calls.append(key)
        if len(calls) == 1:
            with pytest.raises(psycopg2.pool.PoolError):
                sync.sharing_changed()                  # begun later, failed
            return True
        if len(calls) == 2:
            raise psycopg2.pool.PoolError("connection pool exhausted")
        return False                                    # sync.pass_on
    monkeypatch.setattr(settings_router, "_read", read)
    sync.sharing_changed()
    assert (sync.sharing_enabled(), sync.serving_enabled()) == (True, False)


def test_a_move_tells_the_hooks_once(monkeypatch):
    stored = {}
    monkeypatch.setattr(settings_router, "_read", lambda key: stored.get(key, True))
    told = []
    sync.sharing_hooks.append(lambda: told.append(sync.serving_enabled()))
    sync.sharing_changed()
    sync.sharing_changed()                              # read again, nothing moved
    stored["sync.pass_on"] = False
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


def test_the_route_moves_the_switch_in_its_own_thread_before_it_answers(node):
    settings_router.put_sync_prefs(settings_router.SyncPrefs(p2p_enabled=True))
    assert sync.serving_enabled()
    settings_router.put_sync_prefs(settings_router.SyncPrefs(pass_on=False))
    assert sync.sharing_enabled() and not sync.serving_enabled()
    settings_router.put_sync_prefs(settings_router.SyncPrefs(p2p_enabled=False))
    assert (sync.sharing_enabled(), sync.serving_enabled()) == (False, False)


def test_a_notify_s_read_that_fails_is_made_again(node, monkeypatch):
    """The chat lane's connection stale when the NOTIFY comes: the read
    fails, and the listener's connection made again reads the move."""
    import psycopg2

    import db_pool
    monkeypatch.setattr(db_pool.Listener, "RETRY_S", 0.1)
    read = settings_router._read
    failed = []

    def once_stale(key):
        if threading.current_thread().name.startswith("chat-lane") and armed.is_set() and not failed:
            failed.append(key)
            raise psycopg2.OperationalError("server closed the connection unexpectedly")
        return read(key)
    armed = threading.Event()
    monkeypatch.setattr(settings_router, "_read", once_stale)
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
    assert failed == ["sync.p2p_enabled"]
    assert (sync.sharing_enabled(), sync.serving_enabled()) == (False, False)

