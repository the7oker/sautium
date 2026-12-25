"""db_pool.Listener, the one way a backend module hears NOTIFY, and
sync_walk.listen, the asyncio loop's.

Seven modules each ran a LISTEN loop of their own that looked at a stop
flag between 1-5 s selects, and four of them were joined one after another
when the backend stopped: five seconds of a Mac's stop on 2026-10-25. The
listener blocks on its connection and a wake socket instead, so a stop ends
it at once. Both retry only their connection's loss, on a backoff; a bug
ends them, said (B-376). Real PostgreSQL (the test cluster) and real threads.
"""

import asyncio
import logging
import os
import secrets
import sys
import threading
import time

import psycopg2
import psycopg2.pool
import pytest

from conftest import PG
from db_pool import Listener
from desktop.p2p import sync_walk


@pytest.fixture(autouse=True)
def _no_page_told(monkeypatch):
    """A stop here tells no page: the hooks another file's import put in
    place (routers.settings) are not this file's. The record itself is
    every test's own (conftest)."""
    import db_pool
    monkeypatch.setattr(db_pool, "_stopped_hooks", [], raising=False)


@pytest.fixture
def channel(monkeypatch):
    """A channel of this test's own on the cluster's maintenance database,
    which config.settings — the listener's DSN — now names."""
    try:
        psycopg2.connect(dbname="postgres", connect_timeout=3, **PG).close()
    except psycopg2.OperationalError:
        pytest.skip("no PostgreSQL")
    from config import settings
    for key, value in dict(postgres_host=PG["host"], postgres_port=PG["port"],
                           postgres_user=PG["user"], postgres_password=PG["password"],
                           postgres_db="postgres").items():
        monkeypatch.setattr(settings, key, value)
    monkeypatch.setattr(Listener, "RETRY_S", 0.1)
    return f"test_listener_{secrets.token_hex(4)}"


@pytest.fixture
def notify(channel):
    conn = psycopg2.connect(dbname="postgres", **PG)
    conn.autocommit = True

    def send(payload: str = "") -> None:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_notify(%s, %s)", (channel, payload))
    yield send
    conn.close()


def _until(cond, within: float = 10) -> None:
    deadline = time.monotonic() + within
    while not cond():
        assert time.monotonic() < deadline, "it never came"
        time.sleep(0.01)


class Heard:
    """What a listener's handlers were called with, in order."""

    def __init__(self):
        self.connects = 0
        self.calls = []

    def on_connect(self):
        self.connects += 1

    def on_notify(self, notifies):
        self.calls.append([n.payload for n in notifies])

    @property
    def payloads(self):
        return [p for call in self.calls for p in call]


def _listening(channel: str) -> list:
    """The backend pids LISTENing on `channel`, by the statement they ran last."""
    with psycopg2.connect(dbname="postgres", **PG) as conn, conn.cursor() as cur:
        cur.execute("SELECT pid FROM pg_stat_activity WHERE query = %s", (f"LISTEN {channel}",))
        return [pid for (pid,) in cur.fetchall()]


def _messages(caplog, level):
    return [r.getMessage() for r in caplog.records if r.name == "db_pool" and r.levelno == level]


def test_a_stop_ends_the_listener_at_once(channel):
    heard = Heard()
    listener = Listener("test-listener", (channel,), heard.on_notify, heard.on_connect)
    listener.start()
    _until(lambda: heard.connects == 1)
    thread = listener._thread
    began = time.monotonic()
    listener.stop()
    assert time.monotonic() - began < 0.5
    assert not thread.is_alive()
    _until(lambda: not _listening(channel))      # its connection closed with it


def test_notifies_reach_the_handler_in_order_and_a_burst_folds(channel, notify):
    held, release = threading.Event(), threading.Event()
    heard = Heard()

    def on_notify(notifies):
        heard.on_notify(notifies)
        held.set()
        assert release.wait(10)
    listener = Listener("test-listener", (channel,), on_notify, heard.on_connect)
    listener.start()
    try:
        _until(lambda: heard.connects == 1)
        notify("1")
        assert held.wait(10)
        for payload in "2345":
            notify(payload)
        time.sleep(0.2)                          # the burst lands while the handler runs
        release.set()
        _until(lambda: len(heard.payloads) == 5)
    finally:
        release.set()
        listener.stop()
    assert heard.payloads == ["1", "2", "3", "4", "5"]
    assert len(heard.calls) < 5


def test_a_dropped_connection_is_said_once_and_listened_again(channel, notify, caplog):
    heard = Heard()
    listener = Listener("test-listener", (channel,), heard.on_notify, heard.on_connect)
    with caplog.at_level(logging.INFO, logger="db_pool"):
        listener.start()
        try:
            _until(lambda: heard.connects == 1)
            with psycopg2.connect(dbname="postgres", **PG) as conn, conn.cursor() as cur:
                cur.execute("SELECT pg_terminate_backend(%s)", (_listening(channel)[0],))
            _until(lambda: heard.connects == 2)      # what was sent meanwhile is swept here
            _until(lambda: len(_listening(channel)) == 1)
            notify("after")
            _until(lambda: heard.payloads == ["after"])
        finally:
            listener.stop()
    assert len(_messages(caplog, logging.WARNING)) == 1
    assert _messages(caplog, logging.INFO) == ["test-listener: listening again"]
    assert _messages(caplog, logging.ERROR) == []


@pytest.fixture
def waits(monkeypatch):
    """The waits of the test listener's thread on its selector, in order —
    its waits between connections (a look at the stop, a 0, left out)."""
    import selectors
    seen = []

    class Recording(selectors.DefaultSelector):
        def select(self, timeout=None):
            if timeout and threading.current_thread().name == "test-listener":
                seen.append(timeout)
            return super().select(timeout)
    monkeypatch.setattr(selectors, "DefaultSelector", Recording)
    return seen


def test_a_connection_that_keeps_failing_is_said_once_and_tried_again_ever_later(channel, monkeypatch,
                                                                                caplog, waits):
    from config import settings
    monkeypatch.setattr(settings, "postgres_port", 1)          # refused at once
    heard = Heard()
    attempts = []
    real_connect = psycopg2.connect
    monkeypatch.setattr(psycopg2, "connect", lambda *a, **kw: attempts.append(1) or real_connect(*a, **kw))
    listener = Listener("test-listener", (channel,), heard.on_notify, heard.on_connect)
    with caplog.at_level(logging.DEBUG, logger="db_pool"):
        listener.start()
        try:
            _until(lambda: len(attempts) >= 4)
            monkeypatch.setattr(settings, "postgres_port", PG["port"])
            _until(lambda: heard.connects == 1)
        finally:
            listener.stop()
    assert waits[:3] == [0.1, 0.2, 0.4]
    assert len(_messages(caplog, logging.WARNING)) == 1
    assert _messages(caplog, logging.INFO) == ["test-listener: listening again"]


def test_the_wait_doubles_to_its_ceiling_and_starts_again_once_a_connection_held(
        channel, monkeypatch, waits):
    monkeypatch.setattr(Listener, "RETRY_MAX_S", 0.4)
    real_connect, attempts = psycopg2.connect, []

    def connect(*a, **kw):
        attempts.append(1)
        if len(attempts) <= 5:
            raise psycopg2.OperationalError("the database system is starting up")
        return real_connect(*a, **kw)
    monkeypatch.setattr(psycopg2, "connect", connect)
    heard = Heard()
    listener = Listener("test-listener", (channel,), heard.on_notify, heard.on_connect)
    listener.start()
    try:
        _until(lambda: heard.connects == 1)
        with real_connect(dbname="postgres", **PG) as conn, conn.cursor() as cur:
            cur.execute("SELECT pg_terminate_backend(%s)", (_listening(channel)[0],))
        _until(lambda: heard.connects == 2)
    finally:
        listener.stop()
    assert waits == [0.1, 0.2, 0.4, 0.4, 0.4, 0.1]


@pytest.mark.parametrize("raised", [psycopg2.OperationalError("its own query's database error"),
                                    psycopg2.pool.PoolError("connection pool exhausted")],
                         ids=["a-database-error", "the-pool-all-in-use"])
def test_a_handler_s_database_error_is_said_and_its_connection_listens_on(channel, notify, caplog, raised):
    """A database error in a handler is the handler's, not the listening
    connection's: dropped and made again, the connection would lose what was
    sent meanwhile on a channel with no sweep. The pool all in use is a busy
    moment, not a bug."""
    heard = Heard()

    def on_notify(notifies):
        heard.on_notify(notifies)
        if len(heard.calls) == 1:
            raise raised
    listener = Listener("test-listener", (channel,), on_notify, heard.on_connect)
    with caplog.at_level(logging.INFO, logger="db_pool"):
        listener.start()
        try:
            _until(lambda: heard.connects == 1)
            notify("first")
            _until(lambda: heard.calls)
            notify("second")
            _until(lambda: heard.payloads == ["first", "second"])
        finally:
            listener.stop()
    assert heard.connects == 1
    assert _messages(caplog, logging.WARNING) == [f"test-listener: its handler failed: {raised}"]
    assert _messages(caplog, logging.ERROR) == []


@pytest.fixture
def incidents(monkeypatch):
    """The incidents a listener reported (db_pool.diag_record), in order."""
    import db_pool
    said = []
    monkeypatch.setattr(db_pool, "diag_record", lambda kind, detail: said.append((kind, detail)))
    return said


def _ended(caplog, listener, channel, message) -> logging.LogRecord:
    """The one error a listener's end was said with, once its thread ended
    by itself and its connection closed."""
    thread = listener._thread
    thread.join(10)
    assert not thread.is_alive()
    _until(lambda: not _listening(channel))
    failed = [r for r in caplog.records if r.name == "db_pool" and r.levelno >= logging.WARNING]
    assert [r.getMessage() for r in failed] == [message]
    assert failed[0].levelno == logging.ERROR
    return failed[0]


def _ran(statement: str) -> list:
    """The backend pids whose last statement was `statement`."""
    with psycopg2.connect(dbname="postgres", **PG) as conn, conn.cursor() as cur:
        cur.execute("SELECT pid FROM pg_stat_activity WHERE query = %s", (statement,))
        return [pid for (pid,) in cur.fetchall()]


@pytest.mark.parametrize("raised", [RuntimeError("a handler's own bug"),
                                    psycopg2.ProgrammingError("a query's own bug")],
                         ids=["a-bug", "a-database-bug"])
def test_a_handler_s_bug_on_the_last_channel_ends_the_listener_said_and_reported(channel, notify, caplog,
                                                                                incidents, raised):
    """B-376: a bug is no reason to listen on — said at each NOTIFY, it
    would be said again for ever; its channel is dropped, said once and
    reported for support, and with the last channel the listener ends."""
    heard = Heard()

    def on_notify(notifies):
        heard.on_notify(notifies)
        raise raised
    listener = Listener("test-listener", (channel,), on_notify, heard.on_connect)
    with caplog.at_level(logging.INFO, logger="db_pool"):
        listener.start()
        try:
            _until(lambda: heard.connects == 1)
            notify("first")
            said = _ended(caplog, listener, channel, f"test-listener: its handler failed on {channel} — "
                                                     f"the last channel dropped, the listener ends")
            assert said.exc_info[1] is raised
        finally:
            listener.stop()
    assert heard.payloads == ["first"] and heard.connects == 1
    assert incidents == [("listen.stopped", {"listener": "test-listener", "channels": [channel],
                                             "error": type(raised).__name__})]


def test_a_handler_s_bug_drops_its_channel_alone(channel, notify, caplog, incidents):
    """One channel's bug does not silence the others on its connection: that
    channel is UNLISTENed, the rest heard as before (the coordinator's word
    on O2, 2026-12-11)."""
    other = f"{channel}_other"
    heard = Heard()
    bug = RuntimeError("the first channel's own bug")

    def on_notify(notifies):
        heard.on_notify(notifies)
        if notifies[0].channel == channel:
            raise bug
    listener = Listener("test-listener", (channel, other), on_notify, heard.on_connect)
    with caplog.at_level(logging.INFO, logger="db_pool"):
        listener.start()
        try:
            _until(lambda: heard.connects == 1)
            notify("dropped")
            _until(lambda: incidents)
            _until(lambda: _ran(f"UNLISTEN {channel}"))
            with psycopg2.connect(dbname="postgres", **PG) as conn, conn.cursor() as cur:
                conn.autocommit = True
                cur.execute("SELECT pg_notify(%s, 'unheard'), pg_notify(%s, 'heard')", (channel, other))
            _until(lambda: heard.payloads == ["dropped", "heard"])
            assert listener._thread.is_alive()
        finally:
            listener.stop()
    assert heard.connects == 1
    assert incidents == [("listen.stopped", {"listener": "test-listener", "channels": [channel],
                                             "error": "RuntimeError"})]
    failed = [r for r in caplog.records if r.name == "db_pool" and r.levelno >= logging.WARNING]
    assert len(failed) == 1 and failed[0].exc_info[1] is bug


def test_a_bug_beside_the_connection_and_its_handlers_ends_the_listener_said(channel, monkeypatch,
                                                                            caplog, incidents):
    heard = Heard()
    real_connect, calls = psycopg2.connect, []

    def connect(*a, **kw):
        if threading.current_thread().name == "test-listener":
            calls.append(1)
            raise ValueError("not psycopg2's")
        return real_connect(*a, **kw)
    monkeypatch.setattr(psycopg2, "connect", connect)
    listener = Listener("test-listener", (channel,), heard.on_notify, heard.on_connect)
    with caplog.at_level(logging.INFO, logger="db_pool"):
        listener.start()
        try:
            said = _ended(caplog, listener, channel, f"test-listener failed — the LISTEN on {channel} ended: "
                                                     f"nothing said there is heard until a restart")
            assert said.exc_info[0] is ValueError
        finally:
            listener.stop()
    assert heard.connects == 0 and len(calls) == 1
    assert incidents == [("listen.stopped", {"listener": "test-listener", "channels": [channel],
                                             "error": "ValueError"})]


def test_a_stop_during_a_connect_runs_no_on_connect(channel, monkeypatch, caplog):
    monkeypatch.setattr(Listener, "STOP_WAIT_S", 0.3)
    connecting, release = threading.Event(), threading.Event()
    real_connect = psycopg2.connect

    def slow_connect(*a, **kw):
        connecting.set()
        assert release.wait(10)
        return real_connect(*a, **kw)
    monkeypatch.setattr(psycopg2, "connect", slow_connect)
    heard = Heard()
    listener = Listener("test-listener", (channel,), heard.on_notify, heard.on_connect)
    listener.start()
    thread = listener._thread
    assert connecting.wait(10)
    with caplog.at_level(logging.WARNING, logger="db_pool"):
        listener.stop()
    release.set()
    thread.join(5)
    assert not thread.is_alive()
    assert heard.connects == 0                   # nothing runs after the stop has returned
    assert _messages(caplog, logging.WARNING) == ["test-listener: still busy 0.3 s after the stop"]
    _until(lambda: not _listening(channel))


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX descriptors")
def test_a_connection_past_descriptor_1023_is_heard(channel, notify):
    """select.select refuses a descriptor past 1023: the listener would have
    gone deaf on a process holding that many."""
    import resource
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    want = 1200
    if soft < want:
        if hard != resource.RLIM_INFINITY and hard < want:
            pytest.skip(f"the descriptor limit stops at {hard}")
        resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
    held = []
    try:
        while not held or held[-1] < 1030:
            held.append(os.open(os.devnull, os.O_RDONLY))
        heard = Heard()
        listener = Listener("test-listener", (channel,), heard.on_notify, heard.on_connect)
        listener.start()
        try:
            _until(lambda: heard.connects == 1)
            notify("high")
            _until(lambda: heard.payloads == ["high"])
        finally:
            listener.stop()
    finally:
        for fd in held:
            os.close(fd)
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


def test_a_stop_waits_for_a_busy_handler_only_so_long(channel, notify, monkeypatch, caplog):
    monkeypatch.setattr(Listener, "STOP_WAIT_S", 0.3)
    busy, release = threading.Event(), threading.Event()
    heard = Heard()

    def on_notify(notifies):
        busy.set()
        assert release.wait(10)
    listener = Listener("test-listener", (channel,), on_notify, heard.on_connect)
    listener.start()
    _until(lambda: heard.connects == 1)
    thread = listener._thread
    notify()
    assert busy.wait(10)
    with caplog.at_level(logging.WARNING, logger="db_pool"):
        began = time.monotonic()
        listener.stop()
        took = time.monotonic() - began
    try:
        assert 0.3 <= took < 1
        assert _messages(caplog, logging.WARNING) == ["test-listener: still busy 0.3 s after the stop"]
    finally:
        release.set()
    thread.join(5)
    assert not thread.is_alive()                 # it ends by itself once the handler returns


def test_a_sweep_that_fails_is_made_again_on_a_new_connection(channel, notify, caplog, waits, monkeypatch):
    """The sweep is the connect's last step: one that failed — the pool's
    connections stale after a PostgreSQL restart — and was left so, would
    leave what came meanwhile waiting for the next NOTIFY of its kind. The
    database answered the connect: a restart leaves one stale connection per
    failed sweep, so as many as the pool keeps idle come after the first
    wait, the rest doubled; said once until one holds."""
    import db_pool
    monkeypatch.setattr(db_pool, "IDLE_CONNECTIONS", 2)
    heard = Heard()

    def on_connect():
        heard.on_connect()
        if heard.connects <= 4:
            raise psycopg2.OperationalError("server closed the connection unexpectedly")
    listener = Listener("test-listener", (channel,), heard.on_notify, on_connect)
    with caplog.at_level(logging.INFO, logger="db_pool"):
        listener.start()
        try:
            _until(lambda: heard.connects == 5)
            _until(lambda: len(_listening(channel)) == 1)
            notify("after")
            _until(lambda: heard.payloads == ["after"])
        finally:
            listener.stop()
    assert waits == [0.1, 0.1, 0.2, 0.4]
    assert _messages(caplog, logging.WARNING) == [
        "test-listener: its sweep failed — swept again on a connection made in 0.1 s: "
        "server closed the connection unexpectedly"]
    assert _messages(caplog, logging.INFO) == ["test-listener: listening again"]
    assert _messages(caplog, logging.ERROR) == []


def test_a_notify_s_sweep_that_fails_is_made_again_on_a_new_connection(channel, notify, caplog):
    """With notify_sweeps the notify's handler reads the whole state, as
    the connect's sweep does: one that failed — its own connection stale —
    is the connect's sweep on a connection made again, or the move it
    answered would wait for the next NOTIFY of its kind."""
    heard = Heard()

    def on_notify(notifies):
        heard.on_notify(notifies)
        if len(heard.calls) == 1:
            raise psycopg2.OperationalError("server closed the connection unexpectedly")
    listener = Listener("test-listener", (channel,), on_notify, heard.on_connect, notify_sweeps=True)
    with caplog.at_level(logging.INFO, logger="db_pool"):
        listener.start()
        try:
            _until(lambda: heard.connects == 1)
            notify("moved")
            _until(lambda: heard.connects == 2)        # swept again on a new connection
            _until(lambda: len(_listening(channel)) == 1)
            notify("after")
            _until(lambda: heard.payloads == ["moved", "after"])
        finally:
            listener.stop()
    assert heard.connects == 2                       # a notify's sweep that held: no reconnect
    assert _messages(caplog, logging.WARNING) == [
        "test-listener: its sweep failed — swept again on a connection made in 0.1 s: "
        "server closed the connection unexpectedly"]
    assert _messages(caplog, logging.ERROR) == []


@pytest.mark.parametrize("raised", [psycopg2.OperationalError("the database is going away"),
                                    ValueError("not psycopg2's")], ids=["psycopg2", "other"])
def test_a_stop_during_a_connect_that_fails_says_nothing_after_it(channel, monkeypatch, caplog, raised):
    monkeypatch.setattr(Listener, "STOP_WAIT_S", 0.3)
    connecting, release = threading.Event(), threading.Event()

    def failing_connect(*a, **kw):
        connecting.set()
        assert release.wait(10)
        raise raised
    monkeypatch.setattr(psycopg2, "connect", failing_connect)
    listener = Listener("test-listener", (channel,), lambda notifies: None)
    listener.start()
    thread = listener._thread
    assert connecting.wait(10)
    with caplog.at_level(logging.WARNING, logger="db_pool"):
        listener.stop()
        release.set()
        thread.join(5)
    assert not thread.is_alive()
    said = [r.getMessage() for r in caplog.records if r.name == "db_pool" and r.levelno >= logging.WARNING]
    assert said == ["test-listener: still busy 0.3 s after the stop"]


# ---------------------------------------------------------------------------
# sync_walk.listen: the asyncio loops' LISTEN (the launcher's two, the
# Docker node's walk and slice cycles)
# ---------------------------------------------------------------------------

def _dsn() -> str:
    return psycopg2.extensions.make_dsn(dbname="postgres", **PG)


def _walk_messages(caplog, level):
    return [r.getMessage() for r in caplog.records
            if r.name == "desktop.p2p.sync_walk" and r.levelno == level]


def test_a_bug_in_a_listen_loop_s_own_step_ends_it_naming_its_channels(channel, caplog):
    """B-376: a bug in the launcher's LISTEN loop (its connect's step read a
    field a bare manager lacked) was said at debug and retried every 5 s,
    for ever — every channel it served deaf, nothing in the log for 45
    minutes. It ends the loop now, reported for support and raised to the
    task's owner, who says it (P2PManager's _said_if_failed, main's
    _host_task)."""
    bug = AttributeError("'P2PManager' object has no attribute '_cert_state'")
    reported = []

    def listening():
        raise bug

    async def scene():
        task = asyncio.create_task(sync_walk.listen_notifications(
            _dsn(), {channel: lambda: None}, lambda: True, on_listening=listening,
            diag_record=lambda kind, detail: reported.append((kind, detail))))
        with pytest.raises(AttributeError) as raised:
            await asyncio.wait_for(task, 10)
        return raised.value

    with caplog.at_level(logging.DEBUG, logger="desktop.p2p.sync_walk"):
        raised = asyncio.run(scene())
    assert raised is bug
    assert raised.__notes__ == [f"the LISTEN on {channel} ended: nothing said there is heard until a restart"]
    assert reported == [("listen.stopped", {"channels": [channel], "error": "AttributeError"})]
    assert [r.getMessage() for r in caplog.records if r.name == "desktop.p2p.sync_walk"] == []
    _until(lambda: not _listening(channel))


def test_a_listen_loop_stopped_while_it_connects_wakes_nobody(channel, monkeypatch):
    running, listened, connect = [True], [], psycopg2.connect

    def stopped_meanwhile(*args, **kwargs):
        running.clear()
        return connect(*args, **kwargs)
    monkeypatch.setattr(sync_walk.psycopg2, "connect", stopped_meanwhile)
    asyncio.run(asyncio.wait_for(sync_walk.listen_notifications(
        _dsn(), {channel: lambda: None}, lambda: bool(running), on_listening=lambda: listened.append(channel)), 10))
    monkeypatch.undo()
    assert listened == []
    _until(lambda: not _listening(channel))


def test_a_bug_in_a_listen_loop_s_handler_drops_its_channel_alone(channel, caplog):
    """The launcher's loops carry channels of different owners (chat,
    support, identity, relay; the walk, the slice cycles, sharing, the load
    meter): one channel's bug is said, reported and that channel dropped —
    the rest heard as before; the loop ends with its last channel."""
    other = f"{channel}_other"
    heard, reported = [], []
    bug = RuntimeError("the first channel's own bug")

    def first():
        heard.append(channel)
        raise bug

    async def scene():
        listening, got = asyncio.Event(), asyncio.Event()

        def second():
            heard.append(other)
            got.set()
            if heard.count(other) == 2:
                raise ValueError("the second channel's own bug, later")
        task = asyncio.create_task(sync_walk.listen_notifications(
            _dsn(), {channel: first, other: second}, lambda: True, on_listening=listening.set,
            diag_record=lambda kind, detail: reported.append((kind, detail))))
        await asyncio.wait_for(listening.wait(), 10)

        def send(*pairs):
            with psycopg2.connect(dbname="postgres", **PG) as conn, conn.cursor() as cur:
                conn.autocommit = True
                for name, payload in pairs:
                    cur.execute("SELECT pg_notify(%s, %s)", (name, payload))
        await asyncio.to_thread(send, (channel, "1"))
        await asyncio.wait_for(asyncio.to_thread(_until, lambda: reported), 15)
        await asyncio.wait_for(asyncio.to_thread(_until, lambda: _ran(f"UNLISTEN {channel}")), 15)
        await asyncio.to_thread(send, (channel, "2"), (other, "1"))
        await asyncio.wait_for(got.wait(), 10)
        assert not task.done()
        await asyncio.to_thread(send, (other, "2"))
        assert await asyncio.wait_for(task, 10) is None      # its last channel gone: ended, said

    with caplog.at_level(logging.INFO, logger="desktop.p2p.sync_walk"):
        asyncio.run(scene())
    assert heard == [channel, other, other]
    assert reported == [("listen.stopped", {"channels": [channel], "error": "RuntimeError"}),
                        ("listen.stopped", {"channels": [other], "error": "ValueError"})]
    failed = [r for r in caplog.records if r.name == "desktop.p2p.sync_walk" and r.levelno >= logging.WARNING]
    assert [r.getMessage() for r in failed] == [
        f"LISTEN {channel}: its handler failed — that channel dropped, the rest listen on",
        f"LISTEN {other}: its handler failed — the last channel dropped, the loop ends"]


def test_a_listen_loop_s_lost_connection_is_said_once_and_listened_again(channel, notify, caplog):
    heard = []

    async def scene():
        up, got = asyncio.Queue(), asyncio.Event()
        task = asyncio.create_task(sync_walk.listen_notifications(
            _dsn(), {channel: lambda: (heard.append(1), got.set())}, lambda: True,
            on_listening=lambda: up.put_nowait(True)))
        await asyncio.wait_for(up.get(), 10)
        pid = (await asyncio.to_thread(_listening, channel))[0]

        def terminate():
            with psycopg2.connect(dbname="postgres", **PG) as conn, conn.cursor() as cur:
                cur.execute("SELECT pg_terminate_backend(%s)", (pid,))
        await asyncio.to_thread(terminate)
        await asyncio.wait_for(up.get(), 10)          # listening again, after its first wait
        await asyncio.to_thread(notify, "after")
        await asyncio.wait_for(got.wait(), 10)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    with caplog.at_level(logging.INFO, logger="desktop.p2p.sync_walk"):
        asyncio.run(scene())
    assert heard == [1]
    warned = _walk_messages(caplog, logging.WARNING)
    assert len(warned) == 1 and warned[0].startswith(f"LISTEN {channel}: ")
    assert warned[0].endswith(" — connecting again in 1 s, doubling to 30 s")
    assert _walk_messages(caplog, logging.INFO) == [f"LISTEN {channel}: listening again"]
    assert _walk_messages(caplog, logging.ERROR) == []


def test_a_listen_loop_s_wait_doubles_to_its_ceiling_and_starts_again_once_it_held(
        channel, monkeypatch, caplog):
    """The waits between connections: 1 s doubling to 30 s while the
    database refuses, the first again after a connection that held."""
    real_connect, real_sleep = psycopg2.connect, asyncio.sleep
    refusals, waits = [7], []

    def connect(*a, **kw):
        if refusals[0]:
            refusals[0] -= 1
            raise psycopg2.OperationalError("the database system is starting up")
        return real_connect(*a, **kw)

    async def sleep(delay, *args):
        waits.append(delay)
        await real_sleep(0)
    monkeypatch.setattr(psycopg2, "connect", connect)
    monkeypatch.setattr(asyncio, "sleep", sleep)

    async def scene():
        up = asyncio.Queue()
        task = asyncio.create_task(sync_walk.listen_notifications(
            _dsn(), {channel: lambda: None}, lambda: True, on_listening=lambda: up.put_nowait(True)))
        await asyncio.wait_for(up.get(), 10)
        pid = (await asyncio.to_thread(_listening, channel))[0]
        refusals[0] = 1

        def terminate():
            with real_connect(dbname="postgres", **PG) as conn, conn.cursor() as cur:
                cur.execute("SELECT pg_terminate_backend(%s)", (pid,))
        await asyncio.to_thread(terminate)
        await asyncio.wait_for(up.get(), 10)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    with caplog.at_level(logging.INFO, logger="desktop.p2p.sync_walk"):
        asyncio.run(scene())
    assert waits == [1, 2, 4, 8, 16, 30, 30, 1, 2]
    assert len(_walk_messages(caplog, logging.WARNING)) == 2       # once for each loss
    # the return said at the first wait that worked: the first loss's, ended
    # by the server's word; the second's never waited
    assert len(_walk_messages(caplog, logging.INFO)) == 1


def test_a_listen_loop_s_handler_meeting_the_database_on_another_connection_listens_on(
        channel, notify, caplog):
    """Its own connection healthy: dropped and made again, it would lose
    what comes meanwhile, as db_pool.Listener would."""
    heard, ups = [], []

    async def scene():
        up, got = asyncio.Event(), asyncio.Event()

        async def on_notes(conn, notes):
            heard.extend(n.payload for n in notes)
            got.set()
            if len(heard) == 1:
                raise psycopg2.OperationalError("canceling statement due to statement timeout")
        task = asyncio.create_task(sync_walk.listen(
            _dsn(), (channel,), on_notes, lambda: True,
            on_listening=lambda: (ups.append(1), up.set())))
        await asyncio.wait_for(up.wait(), 10)
        for payload in ("first", "second"):
            got.clear()
            await asyncio.to_thread(notify, payload)
            await asyncio.wait_for(got.wait(), 10)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    with caplog.at_level(logging.INFO, logger="desktop.p2p.sync_walk"):
        asyncio.run(scene())
    assert heard == ["first", "second"] and ups == [1]
    assert _walk_messages(caplog, logging.WARNING) == [
        f"LISTEN {channel}: a handler failed: canceling statement due to statement timeout"]


def test_a_listen_loop_s_handler_that_ends_its_own_connection_connects_again(channel, notify, caplog):
    """The handler's query on the loop's own connection (P2PManager's wake
    ping) met its end: that is the connection's loss."""
    ups = []

    async def scene():
        up = asyncio.Queue()

        async def on_notes(conn, notes):
            with conn.cursor() as cur:
                cur.execute("SELECT pg_terminate_backend(pg_backend_pid())")
        task = asyncio.create_task(sync_walk.listen(
            _dsn(), (channel,), on_notes, lambda: True,
            on_listening=lambda: (ups.append(1), up.put_nowait(True))))
        await asyncio.wait_for(up.get(), 10)
        await asyncio.to_thread(notify)
        await asyncio.wait_for(up.get(), 10)          # its connection made again
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    with caplog.at_level(logging.INFO, logger="desktop.p2p.sync_walk"):
        asyncio.run(scene())
    assert ups == [1, 1]
    assert len(_walk_messages(caplog, logging.WARNING)) == 1


def test_a_listen_loop_s_wait_refused_its_socket_connects_again_ever_later(channel, notify, monkeypatch,
                                                                          caplog):
    """Out of descriptors, the wait's own socket refused while the connect
    holds: the environment's, not a bug — the loop connects again, its waits
    doubling round after round (a connect that held is not a wait that
    worked), said once, its return at the first wait that worked."""
    import errno
    real_wait, real_sleep, refusals, waits = sync_walk.wait_readable, asyncio.sleep, [3], []

    async def wait_readable(conn):
        if refusals[0]:
            refusals[0] -= 1
            raise OSError(errno.EMFILE, "Too many open files")
        await real_wait(conn)

    async def sleep(delay, *args):
        waits.append(delay)
        await real_sleep(0)
    monkeypatch.setattr(sync_walk, "wait_readable", wait_readable)
    monkeypatch.setattr(asyncio, "sleep", sleep)

    async def scene():
        got, sent = asyncio.Event(), []
        # a NOTIFY at every round's LISTEN: the round whose wait works hears it
        task = asyncio.create_task(sync_walk.listen_notifications(
            _dsn(), {channel: got.set}, lambda: True,
            on_listening=lambda: sent.append(asyncio.create_task(asyncio.to_thread(notify)))))
        await asyncio.wait_for(got.wait(), 10)
        await asyncio.gather(*sent)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    with caplog.at_level(logging.INFO, logger="desktop.p2p.sync_walk"):
        asyncio.run(scene())
    assert waits == [1, 2, 4]
    warned = _walk_messages(caplog, logging.WARNING)
    assert len(warned) == 1 and "Too many open files" in warned[0]
    assert _walk_messages(caplog, logging.INFO) == [f"LISTEN {channel}: listening again"]


def test_a_listen_loop_s_handler_raising_an_os_error_drops_its_channel(channel, notify):
    """A handler's own OSError (a transport's reset) is its bug to say, not
    the connection's loss: only the wait's socket is the environment's."""
    reset = ConnectionResetError("a peer's stream reset")
    reported = []

    async def scene():
        up = asyncio.Event()

        async def on_notes(conn, notes):
            raise reset
        task = asyncio.create_task(sync_walk.listen(
            _dsn(), (channel,), on_notes, lambda: True, on_listening=up.set,
            diag_record=lambda kind, detail: reported.append((kind, detail))))
        await asyncio.wait_for(up.wait(), 10)
        await asyncio.to_thread(notify)
        assert await asyncio.wait_for(task, 10) is None

    asyncio.run(scene())
    assert reported == [("listen.stopped", {"channels": [channel], "error": "ConnectionResetError"})]


# -- what stopped, said to the owner until a restart (B-379, LISTEN-NOTICE-1) --------------------

@pytest.fixture
def stopped(monkeypatch):
    """Each time the process's record told its hooks, with how many listeners it held."""
    import db_pool
    told = []
    monkeypatch.setattr(db_pool, "_stopped_hooks", [lambda: told.append(len(db_pool._stopped))])
    return told


def _stops(name: str) -> list:
    import db_pool
    return [(s["channels"], s["error"]) for e in db_pool.listeners_stopped() if e["name"] == name
            for s in e["stops"]]


def test_a_dropped_channel_is_the_process_s_to_say_until_a_restart(channel, notify, incidents, stopped):
    """A handler's bug drops its channel alone: the process records it by the
    listener's name — whatever the diagnostics switch, which governs only the
    incident, written first — and tells its hooks (This machine's word),
    while the other channel listens on; a later stop of the same listener is
    kept beside it with its own error and moment."""
    import db_pool
    other = f"{channel}_other"
    heard = Heard()

    def on_notify(notifies):
        heard.on_notify(notifies)
        raise (RuntimeError if notifies[0].channel == channel else ValueError)("a handler's own bug")
    listener = Listener("test-listener", (channel, other), on_notify, heard.on_connect)
    listener.start()
    try:
        _until(lambda: heard.connects == 1)
        notify("dropped")
        _until(lambda: stopped)
        assert listener._thread.is_alive()
        assert _stops("test-listener") == [([channel], "RuntimeError")] and len(incidents) == 1
        with psycopg2.connect(dbname="postgres", **PG) as conn, conn.cursor() as cur:
            conn.autocommit = True
            cur.execute("SELECT pg_notify(%s, 'the last')", (other,))
        _until(lambda: len(stopped) == 2)
    finally:
        listener.stop()
    assert _stops("test-listener") == [([channel], "RuntimeError"), ([other], "ValueError")]
    [entry] = db_pool.listeners_stopped()
    assert entry["stops"][0]["at"] <= entry["stops"][1]["at"]
    assert stopped == [1, 1]


def test_a_listener_ended_by_its_own_bug_is_the_process_s_to_say(channel, incidents, stopped):
    def connect_bug():
        raise KeyError("the sweep's own bug")
    listener = Listener("test-listener", (channel,), lambda notifies: None, connect_bug)
    listener.start()
    try:
        _until(lambda: stopped)
        listener._thread.join(10)
    finally:
        listener.stop()
    assert _stops("test-listener") == [([channel], "KeyError")]


def test_nothing_is_said_while_every_listener_runs(channel, notify, incidents, stopped):
    import db_pool
    heard = Heard()
    listener = Listener("test-listener", (channel,), heard.on_notify, heard.on_connect)
    listener.start()
    try:
        _until(lambda: heard.connects == 1)
        notify("heard")
        _until(lambda: heard.payloads == ["heard"])
    finally:
        listener.stop()
    assert db_pool.listeners_stopped() == [] and stopped == []


def test_a_listen_loop_s_stops_reach_its_process_s_record(channel, notify, stopped):
    """The backend's asyncio loops (the walk's and the slice cycles' triggers,
    main.py) name themselves through `on_stopped`: a dropped channel and a
    loop's own end each reach the record, after the incident, the end with
    every channel it had."""
    import db_pool
    import functools
    other = f"{channel}_other"
    said = []

    def bug():
        raise RuntimeError("the first channel's own bug")

    def record(kind, detail):
        said.append(("incident", detail["channels"]))

    def stopped_as(name):
        partial = functools.partial(db_pool.listen_stopped, name)

        def on_stopped(channels, e):
            said.append(("record", channels))
            partial(channels, e)
        return on_stopped

    async def scene():
        up = asyncio.Event()
        dropping = asyncio.create_task(sync_walk.listen_notifications(
            _dsn(), {channel: bug, other: lambda: None}, lambda: True, on_listening=up.set,
            diag_record=record, on_stopped=stopped_as("test-walk-listen")))
        await asyncio.wait_for(up.wait(), 10)
        await asyncio.to_thread(notify)
        await asyncio.wait_for(asyncio.to_thread(_until, lambda: stopped), 15)
        assert not dropping.done()
        dropping.cancel()
        await asyncio.gather(dropping, return_exceptions=True)

        def listening():
            raise AttributeError("the loop's own bug")
        with pytest.raises(AttributeError):
            await asyncio.wait_for(sync_walk.listen_notifications(
                _dsn(), {channel: lambda: None, other: lambda: None}, lambda: True, on_listening=listening,
                diag_record=record, on_stopped=stopped_as("test-cycle-listen")), 10)

    asyncio.run(scene())
    assert _stops("test-walk-listen") == [([channel], "RuntimeError")]
    assert _stops("test-cycle-listen") == [([channel, other], "AttributeError")]
    assert said == [("incident", [channel]), ("record", [channel]),
                    ("incident", [channel, other]), ("record", [channel, other])]
    assert stopped == [1, 2]


def test_a_listener_made_anew_is_said_no_more(channel, notify, incidents, stopped):
    """Its owner made it again in this process (background work switched off
    and on, a client restarted): what it served is heard again, so the line
    and the trail go with its record — and a start with no stop recorded
    tells nobody."""
    import db_pool

    def connect_bug():
        raise KeyError("the sweep's own bug")
    first = Listener("test-listener", (channel,), lambda notifies: None, connect_bug)
    first.start()
    try:
        _until(lambda: stopped)
        first._thread.join(10)
    finally:
        first.stop()
    assert _stops("test-listener") == [([channel], "KeyError")]
    heard = Heard()
    again = Listener("test-listener", (channel,), heard.on_notify, heard.on_connect)
    again.start()
    try:
        assert db_pool.listeners_stopped() == [] and stopped == [1, 0]
        _until(lambda: heard.connects == 1)
        other = Listener("test-other", (channel,), heard.on_notify)
        other.start()
        other.stop()
        assert stopped == [1, 0]
    finally:
        again.stop()
