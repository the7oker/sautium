"""A launcher's own LISTEN loops, said on More › This machine (B-390,
LISTEN-NOTICE-2).

On a launcher the loops for chat, support, identity and relay and the sync
triggers run in the launcher's process (desktop/p2p/p2p_manager.py), which no
page reads. The launcher tells its backend the whole set
(desktop/backend_serve.LoopsStopped, NOTIFY sautium_launcher_stopped), and
the backend holds it beside its own (db_pool.launcher_stopped). Each side
says its word whenever its own LISTEN is made — the backend asks, the
launcher's loops tell — and the launcher tells every backend it starts,
which announces itself only once it listens. Real PostgreSQL, real threads,
the launcher's real loops on a bare manager.
"""

import asyncio
import logging
import re
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import psycopg2
import psycopg2.pool
import pytest

import db_pool
from desktop import backend_serve
from desktop.backend_serve import ASK_CHANNEL, P2P_LOOP, STOPPED_CHANNEL, SYNC_LOOP, LoopsStopped
from desktop.p2p import p2p_manager

ROOT = Path(__file__).resolve().parent.parent


def _until(cond, within: float = 10) -> None:
    deadline = time.monotonic() + within
    while not cond():
        assert time.monotonic() < deadline, "it never came"
        time.sleep(0.01)


def _held() -> list:
    """What the backend says stopped, by name and each stop's channels and error."""
    return [(e["name"], [(s["channels"], s["error"]) for s in e["stops"]]) for e in db_pool.listeners_stopped()]


@pytest.fixture
def backend(scratch_dsn, monkeypatch):
    """This process as a launcher's backend over the module's database: the
    listener's DSN (settings) and the pool its ask goes through name it. The
    hooks — what tells the pages — count their calls."""
    from config import settings
    url = urlsplit(scratch_dsn)
    for key, value in dict(postgres_host=url.hostname, postgres_port=url.port, postgres_user=url.username,
                           postgres_password=url.password, postgres_db=url.path.lstrip("/")).items():
        monkeypatch.setattr(settings, key, value)
    pool = psycopg2.pool.ThreadedConnectionPool(1, 4, dsn=scratch_dsn)
    monkeypatch.setattr(db_pool, "_pool", pool)
    monkeypatch.setattr(db_pool.Listener, "RETRY_S", 0.1)
    told = []
    monkeypatch.setattr(db_pool, "_stopped_hooks", [lambda: told.append(_held())])
    monkeypatch.setattr(db_pool, "_launcher_listener", None)
    yield SimpleNamespace(dsn=scratch_dsn, told=told)
    db_pool.stop_hearing_the_launcher()
    pool.closeall()


@pytest.fixture
def launcher(backend):
    """The launcher's record — the ServiceManager's one — over the same database;
    every word it owes gone before the next test listens."""
    record = LoopsStopped(lambda: backend.dsn)
    yield record
    _sent(record)


def _sent(record: LoopsStopped) -> None:
    """Every word asked of the record so far has gone."""
    with record._said:
        assert record._said.wait_for(lambda: record._sent == record._owed, 10)


def _told(record: LoopsStopped) -> None:
    record.tell()
    _sent(record)


def _kept(record: LoopsStopped, name: str, channels: list, error: str) -> None:
    """A stop in the launcher's record, told to no one."""
    with record._said:
        record._stopped[name] = {"name": name, "stops": [
            {"channels": channels, "error": error, "at": "2026-12-11T10:00:00+00:00"}]}


def _notify(dsn: str, channel: str, payload: str = "") -> None:
    conn = psycopg2.connect(dsn)
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SELECT pg_notify(%s, %s)", (channel, payload))
    finally:
        conn.close()


class LauncherLoop:
    """The launcher's sync-trigger loop (P2PManager._sync_notification_listener)
    on a bare manager, on an event loop of its own thread, as the launcher
    runs it. `request` is the walk's — a test makes it a bug."""

    def __init__(self, dsn: str, record: LoopsStopped, request=lambda why: None):
        manager = p2p_manager.P2PManager.__new__(p2p_manager.P2PManager)

        async def nothing(*_):
            return None

        manager.db_dsn, manager._running, manager._loops_stopped = dsn, True, record
        manager._walk = SimpleNamespace(request=request)
        manager._mb_cycle = SimpleNamespace(request=lambda why: None, refresh_sources=nothing)
        manager._lb_cycle = SimpleNamespace(request=lambda why: None, pages_waiting=nothing)
        manager._lock_follower = SimpleNamespace(check=lambda: None)
        manager._quiet_hours = SimpleNamespace(changed=lambda: None)
        manager._sharing_changed = manager._dumps_changed = nothing
        manager._diag_record = lambda kind, detail: None
        self.manager = manager
        self.listening = threading.Event()
        self.ended = threading.Event()
        self._loop = asyncio.new_event_loop()
        again = manager._listening_again

        def listening_again():
            again()
            self.listening.set()
        manager._listening_again = listening_again
        self._thread = threading.Thread(target=self._run, daemon=True, name="test-launcher-loop")
        self._thread.start()
        assert self.listening.wait(10)

    def _run(self):
        async def run():
            self._task = asyncio.current_task()
            try:
                await self.manager._sync_notification_listener()
            finally:
                self.ended.set()
        try:
            self._loop.run_until_complete(run())
        except (asyncio.CancelledError, Exception):
            pass                # a test's bug ends the loop: said by its record, read there
        finally:
            self._loop.close()

    def stop(self):
        self.manager._running = False
        if not self.ended.is_set():
            self._loop.call_soon_threadsafe(self._task.cancel)
        self._thread.join(10)


# -- the round trip ----------------------------------------------------------------------------

def test_a_launcher_loops_stop_reaches_its_backend_and_is_said_beside_its_own(backend, launcher):
    db_pool.hear_the_launcher()
    db_pool.listen_stopped("chat-sse-listener", ["sautium_chat"], RuntimeError("the backend's own"))
    launcher.stopped(SYNC_LOOP, ["sautium_quiet"], KeyError("a handler's bug"))
    _until(lambda: len(db_pool.listeners_stopped()) == 2)
    assert _held() == [("chat-sse-listener", [(["sautium_chat"], "RuntimeError")]),
                       (SYNC_LOOP, [(["sautium_quiet"], "KeyError")])]
    [said] = [e for e in db_pool.listeners_stopped() if e["name"] == SYNC_LOOP]
    assert said["stops"][0]["at"].endswith("+00:00")
    # The pages were told at the backend's stop and at the launcher's word, each once
    assert len(backend.told) == 2


def test_a_launcher_loops_bug_is_told_by_its_loops_name(backend, launcher):
    """The real loop: the walk's request fails, the channel drops, the rest
    listen on (sync_walk.listen), and the stop reaches the backend."""
    db_pool.hear_the_launcher()

    def bug(why):
        raise ValueError("the walk's bug")
    loop = LauncherLoop(backend.dsn, launcher, request=bug)
    try:
        _notify(backend.dsn, "sautium_sync_request")
        _until(lambda: _held() == [(SYNC_LOOP, [(["sautium_sync_request"], "ValueError")])])
        assert not loop.ended.is_set()          # the other channels listen on
    finally:
        loop.stop()


# -- the race: a word sent while the other side did not listen ---------------------------------

def test_a_backend_started_after_the_stop_learns_it_at_its_start(backend, launcher, monkeypatch):
    """The stop's word reached no backend; none of the launcher's loops
    listens to answer the new backend's ask (both stopped, say). The
    launcher tells every backend it starts once it is up — which it says
    only after its LISTEN is in place (hear_the_launcher returns first)."""
    import subprocess
    import sys
    from desktop import utils
    from desktop.service_manager import ServiceManager
    _kept(launcher, P2P_LOOP, [], "RuntimeError")
    _told(launcher)                             # to no backend
    db_pool.hear_the_launcher()
    monkeypatch.setattr(utils, "keep_awake", lambda on: None)
    sm = ServiceManager({"ports": {"web": 18999}})
    sm.loops_stopped = launcher
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    sm.backend_proc = proc
    try:
        sm._backend_up(proc)
        _until(lambda: _held() == [(P2P_LOOP, [([], "RuntimeError")])])
    finally:
        sm._backend_stopping = True             # the watchdog's death is no crash
        proc.kill()
        proc.wait()


def test_a_backend_that_connects_second_asks_and_a_launcher_loop_answers(backend, launcher):
    loop = LauncherLoop(backend.dsn, launcher)
    try:
        _kept(launcher, P2P_LOOP, ["sautium_chat"], "RuntimeError")
        _told(launcher)                         # to no backend
        db_pool.hear_the_launcher()
        _until(lambda: _held() == [(P2P_LOOP, [(["sautium_chat"], "RuntimeError")])])
    finally:
        loop.stop()


def test_a_launcher_loop_that_connects_second_tells_the_backend(backend, launcher):
    db_pool.hear_the_launcher()
    _kept(launcher, P2P_LOOP, ["sautium_diag"], "TypeError")      # a stop the backend did not hear
    loop = LauncherLoop(backend.dsn, launcher)
    try:
        _until(lambda: _held() == [(P2P_LOOP, [(["sautium_diag"], "TypeError")])])
    finally:
        loop.stop()


def test_the_last_word_is_the_set_as_it_is_last(backend, launcher):
    """Stops and asks from many threads at once: one sender, every word the
    set when it goes, so the backend ends on the record's last state."""
    db_pool.hear_the_launcher()

    def stop(k):
        launcher.stopped(SYNC_LOOP if k % 2 else P2P_LOOP, [f"channel_{k}"], RuntimeError(str(k)))
        launcher.tell()
    threads = [threading.Thread(target=stop, args=(k,)) for k in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    _sent(launcher)
    _until(lambda: sum(len(e["stops"]) for e in db_pool.listeners_stopped()) == 16)
    with launcher._said:
        kept = sorted(launcher._stopped.values(), key=lambda e: e["name"])
    assert [(e["name"], sorted(s["channels"][0] for s in e["stops"])) for e in kept] == sorted(
        (e["name"], sorted(s["channels"][0] for s in e["stops"])) for e in db_pool.listeners_stopped())


# -- a loop coming back ------------------------------------------------------------------------

def test_a_loop_coming_back_clears_its_mark(backend, launcher):
    """A new P2PManager starts its loops anew (reset), and the first that
    listens tells the backend: the line goes, and the pages are told."""
    db_pool.hear_the_launcher()
    launcher.stopped(SYNC_LOOP, ["sautium_sharing"], AttributeError("a bug"))
    _until(lambda: _held() != [])
    told = len(backend.told)
    launcher.reset()
    loop = LauncherLoop(backend.dsn, launcher)
    try:
        _until(lambda: _held() == [])
        assert len(backend.told) == told + 1 and backend.told[-1] == []
    finally:
        loop.stop()


def test_the_same_set_again_tells_no_page(backend, launcher):
    db_pool.hear_the_launcher()
    launcher.stopped(SYNC_LOOP, ["sautium_sharing"], AttributeError("a bug"))
    _until(lambda: _held() != [])
    told = len(backend.told)
    _told(launcher)
    _told(launcher)
    _notify(backend.dsn, STOPPED_CHANNEL, "[]")          # a word after them, to know they came
    _until(lambda: _held() == [])
    assert len(backend.told) == told + 1


# -- the boundary ------------------------------------------------------------------------------

_STOP = {"channels": ["sautium_chat"], "error": "RuntimeError", "at": "2026-12-11T10:00:00+00:00"}


@pytest.mark.parametrize("payload", [
    "", "not json", "{}", '"a string"',
    '[{"name": "chat-sse-listener", "stops": [%s]}]',                     # not the launcher's
    '[{"name": "launcher-p2p-listen", "stops": []}]',                     # a name with no stop
    '[{"name": "launcher-p2p-listen", "stops": [%s]}, {"name": "launcher-p2p-listen", "stops": [%s]}]',
    '[{"name": "launcher-p2p-listen", "stops": [%s], "more": 1}]',
    '[{"name": "launcher-p2p-listen", "stops": [{"channels": ["Bad Channel"], "error": "E", '
    '"at": "2026-12-11T10:00:00+00:00"}]}]',
    '[{"name": "launcher-p2p-listen", "stops": [{"channels": [], "error": "<b>E</b>", '
    '"at": "2026-12-11T10:00:00+00:00"}]}]',
    '[{"name": "launcher-p2p-listen", "stops": [{"channels": [], "error": "E", "at": "2026-12-11T10:00:00"}]}]',
    '[{"name": "launcher-p2p-listen", "stops": [{"channels": [], "error": "E", "at": "yesterday"}]}]',
])
def test_a_word_that_is_not_the_launchers_set_is_refused(payload):
    import json
    assert backend_serve.read_stopped(payload.replace("%s", json.dumps(_STOP))) is None


def test_a_word_nested_past_the_decoders_depth_is_refused():
    assert backend_serve.read_stopped("[" * 3999 + "]" * 3999) is None


def test_a_moment_is_kept_in_utc():
    """The page orders the stops by the moment's text."""
    import json
    word = [{"name": SYNC_LOOP, "stops": [{**_STOP, "at": "2026-12-11T12:00:00+02:00"}]}]
    [entry] = backend_serve.read_stopped(json.dumps(word))
    assert entry["stops"][0]["at"] == "2026-12-11T10:00:00+00:00"


def test_the_word_is_bounded():
    import json
    many = [{"name": P2P_LOOP, "stops": [_STOP] * 33}]
    assert backend_serve.read_stopped(json.dumps(many)) is None
    long = [{"name": P2P_LOOP, "stops": [{**_STOP, "channels": ["c" * 60] * 140}]}]
    assert len(json.dumps(long)) > 8000 and backend_serve.read_stopped(json.dumps(long)) is None
    both = [{"name": P2P_LOOP, "stops": [_STOP]}, {"name": SYNC_LOOP, "stops": [_STOP, _STOP]}]
    assert backend_serve.read_stopped(json.dumps(both)) == both


def test_a_malformed_word_is_said_and_dropped_and_the_listener_listens_on(backend, launcher, caplog):
    db_pool.hear_the_launcher()
    with caplog.at_level(logging.WARNING, logger="db_pool"):
        _notify(backend.dsn, STOPPED_CHANNEL, '[{"name": "not-a-loop", "stops": []}]')
        launcher.stopped(SYNC_LOOP, ["sautium_sharing"], AttributeError("a bug"))
        _until(lambda: _held() == [(SYNC_LOOP, [(["sautium_sharing"], "AttributeError")])])
    assert any("not the launcher's set" in r.getMessage() for r in caplog.records)
    assert "launcher-listen" not in [e["name"] for e in db_pool.listeners_stopped()]


def _word(name: str, channel: str, error: str) -> str:
    import json
    return json.dumps([{"name": name, "stops": [{**_STOP, "channels": [channel], "error": error}]}])


def test_the_words_of_one_read_are_each_read_and_the_newest_set_holds(backend, caplog):
    """Words that arrive together reach the handler as one call (Listener,
    a burst cleared together): a foreign word after the launcher's set hides
    it from nobody, and one before it is still said (B-501)."""
    from psycopg2.extensions import Notify
    db_pool.hear_the_launcher()
    heard = db_pool._launcher_listener.on_notify
    first, second = _word(SYNC_LOOP, "sautium_quiet", "KeyError"), _word(P2P_LOOP, "sautium_chat", "TypeError")
    with caplog.at_level(logging.WARNING, logger="db_pool"):
        heard([Notify(1, STOPPED_CHANNEL, first), Notify(2, STOPPED_CHANNEL, "not json")])
        assert _held() == [(SYNC_LOOP, [(["sautium_quiet"], "KeyError")])]
        heard([Notify(2, STOPPED_CHANNEL, "{}"), Notify(1, STOPPED_CHANNEL, second),
               Notify(2, STOPPED_CHANNEL, "[1]")])
        assert _held() == [(P2P_LOOP, [(["sautium_chat"], "TypeError")])]
        heard([Notify(1, STOPPED_CHANNEL, first), Notify(1, STOPPED_CHANNEL, second)])
    assert _held() == [(P2P_LOOP, [(["sautium_chat"], "TypeError")])]
    assert len([r for r in caplog.records if "not the launcher's set" in r.getMessage()]) == 3
    # The pages were told once a read, of its newest set alone
    assert backend.told == [[(SYNC_LOOP, [(["sautium_quiet"], "KeyError")])],
                            [(P2P_LOOP, [(["sautium_chat"], "TypeError")])]]


def test_a_set_and_a_foreign_word_sent_together_reach_the_backend_both(backend, caplog):
    """The two committed in one transaction reach the listener together: the
    set holds and the foreign word is said, whichever read each came in."""
    db_pool.hear_the_launcher()
    conn = psycopg2.connect(backend.dsn)
    try:
        with caplog.at_level(logging.WARNING, logger="db_pool"):
            with conn, conn.cursor() as cur:
                cur.execute("SELECT pg_notify(%s, %s)", (STOPPED_CHANNEL, _word(SYNC_LOOP, "sautium_quiet", "E")))
                cur.execute("SELECT pg_notify(%s, %s)", (STOPPED_CHANNEL, "not the launcher's"))
            _until(lambda: any("not the launcher's set" in r.getMessage() for r in caplog.records))
            _until(lambda: _held() == [(SYNC_LOOP, [(["sautium_quiet"], "E")])])
    finally:
        conn.close()


# -- the backend's start -----------------------------------------------------------------------

def test_the_start_waits_for_the_listen_or_for_a_listener_that_will_never_listen(backend, monkeypatch):
    """hear_the_launcher returns once the LISTEN is in place; a listener whose
    thread ends without one (stopped while the database refused it) holds
    no start for ever."""
    from config import settings
    db_pool.hear_the_launcher()
    assert any(r == f"LISTEN {STOPPED_CHANNEL}" for r in _queries(backend.dsn))
    db_pool.stop_hearing_the_launcher()
    monkeypatch.setattr(settings, "postgres_port", 1)        # refused, retried
    listener = db_pool.Listener("test-never", ("test_never",), lambda notifies: None)
    listener.start()
    waited = threading.Thread(target=listener.wait_listening, daemon=True)
    waited.start()
    waited.join(0.3)
    assert waited.is_alive()
    listener.stop()
    waited.join(5)
    assert not waited.is_alive()


def _queries(dsn: str) -> list:
    with psycopg2.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("SELECT query FROM pg_stat_activity WHERE datname = current_database()")
        return [q for (q,) in cur.fetchall()]


def test_a_docker_node_hears_no_launcher():
    """A Docker node's loops run in the backend's process (main.py's, under
    serves_peer_surface) and are recorded there: only a launcher's backend
    listens for a launcher's word, before its bind."""
    text = (ROOT / "backend" / "main.py").read_text(encoding="utf-8")
    assert len(re.findall(r"\bhear_the_launcher\(", text)) == 0
    calls = re.findall(r"\n( +)if device_auth\.launcher_mode\(\):\n((?:\1 .*\n)+)", text)
    assert any("asyncio.to_thread(hear_the_launcher)" in body for _, body in calls)
    assert text.count("to_thread(hear_the_launcher)") == 1
