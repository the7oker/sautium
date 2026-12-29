"""The backend's readiness is two events (desktop/service_manager.py,
_await_ready): its announcement carrying this start's token, sent once
uvicorn is bound (desktop/backend_serve.py), or its process ending — no
/health poll. The signal itself runs through PostgreSQL; the wait's other
verdicts use a socket that carries notify payloads in place of the LISTEN
connection, and real processes."""

import os
import socket
import subprocess
import sys
import threading
import types

import psycopg2
import pytest

from desktop import backend_serve, service_manager
from desktop.service_manager import ServiceManager

PG = dict(host=os.environ.get("SAUTIUM_TEST_PGHOST", "postgres"),
          port=int(os.environ.get("SAUTIUM_TEST_PGPORT", "5432")),
          user=os.environ.get("SAUTIUM_TEST_PGUSER", "musicai"),
          password=os.environ.get("SAUTIUM_TEST_PGPASSWORD", "supervisor"))


@pytest.fixture(autouse=True)
def doubted(monkeypatch):
    """The core's packages looked at after a failed start: never this machine's own."""
    looked = []
    monkeypatch.setattr(ServiceManager, "_doubt_the_core", lambda self: looked.append(True))
    return looked


class FakeListener:
    """select()-able like a psycopg2 connection; poll() moves what arrived
    into notifies — newline-separated payloads written to the other end."""

    def __init__(self):
        self.sock, self.peer = socket.socketpair()
        self.notifies = []
        self.broken = False
        self.closed = False

    def fileno(self):
        return self.sock.fileno()

    def notify(self, payload: str):
        self.peer.send(payload.encode() + b"\n")

    def poll(self):
        if self.broken:
            raise psycopg2.OperationalError("server closed the connection unexpectedly")
        data = self.sock.recv(4096).decode()
        self.notifies += [types.SimpleNamespace(payload=p) for p in data.split("\n") if p]

    def close(self):
        self.closed = True
        self.sock.close()
        self.peer.close()


@pytest.fixture(autouse=True)
def steps(monkeypatch):
    """What the database says of a one-time step at each asking, the last word stays: none at work."""
    said = [False]

    def asked(dsn):
        word = said.pop(0) if len(said) > 1 else said[0]
        if isinstance(word, Exception):
            raise word
        return word
    monkeypatch.setattr(backend_serve, "steps_at_work", asked)
    return said


@pytest.fixture
def wake():
    r, w = socket.socketpair()
    yield r, w
    r.close()
    w.close()


@pytest.fixture
def dsn():
    url = f"postgresql://{PG['user']}:{PG['password']}@{PG['host']}:{PG['port']}/postgres"
    try:
        psycopg2.connect(url, connect_timeout=3).close()
    except psycopg2.OperationalError as e:
        pytest.skip(f"no PostgreSQL for the readiness signal test: {e}")
    return url


def test_the_announcement_reaches_the_listener_through_postgres(dsn, wake):
    """Both ends of the real signal over one channel: the backend's
    announce_ready and the launcher's listen_for_ready."""
    listener = backend_serve.listen_for_ready(dsn)
    try:
        backend_serve.announce_ready(dsn, "an-earlier-start")
        backend_serve.announce_ready(dsn, "tok")
        assert ServiceManager._next_verdict(listener, wake[0], "tok", 5) == "ready"
    finally:
        listener.close()


def test_ready_is_this_starts_token(wake):
    listener = FakeListener()
    listener.notify("an-earlier-start")
    listener.notify("tok")
    assert ServiceManager._next_verdict(listener, wake[0], "tok", 5) == "ready"


def test_another_starts_token_waits_on_to_the_deadline(wake):
    listener = FakeListener()
    listener.notify("an-earlier-start")
    assert ServiceManager._next_verdict(listener, wake[0], "tok", 0.3) is None


def test_a_broken_listen_connection_is_lost(wake):
    listener = FakeListener()
    listener.broken = True
    listener.notify("tok")
    assert ServiceManager._next_verdict(listener, wake[0], "tok", 5) == "lost"


def test_the_process_ending_wakes_the_wait():
    listener = FakeListener()
    wake_r, wake_w = socket.socketpair()
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    threading.Thread(target=ServiceManager._signal_exit, args=(proc, wake_w),
                     daemon=True).start()
    assert ServiceManager._next_verdict(listener, wake_r, "tok", 10) == "exited"
    wake_r.close()


@pytest.mark.parametrize("answers", [False, True])
def test_a_backend_that_ends_at_its_start_has_its_packages_looked_at(tmp_path, monkeypatch, doubted, answers):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(ServiceManager, "_backend_up", lambda self, proc: None)
    listener = FakeListener()
    if answers:
        listener.notify("tok")
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)" if answers else "pass"])
    sm = ServiceManager({"ports": {"web": 18999}})
    sm.backend_proc = proc
    try:
        assert sm._await_ready(proc, listener, "tok") == (None if answers else "The backend stopped while starting")
        assert doubted == ([] if answers else [True])
    finally:
        proc.kill()
        proc.wait()


@pytest.mark.parametrize("said", ["_closed", "_backend_stopping"])
def test_a_backend_our_own_stop_ended_has_no_package_looked_at(tmp_path, monkeypatch, doubted, said):
    """Quit during a start: the launcher's process stayed until the whole core
    was read, its window gone."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    sm = ServiceManager({"ports": {"web": 18999}})
    sm.backend_proc = proc
    setattr(sm, said, True)
    assert sm._await_ready(proc, FakeListener(), "tok") == "The backend stopped while starting"
    assert doubted == []


def test_a_backend_that_answers_after_its_window_is_reported_up(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(service_manager, "_READY_PATIENCE_SECONDS", 0.3)
    came_up = threading.Event()
    monkeypatch.setattr(ServiceManager, "_backend_up",
                        lambda self, proc: came_up.set())
    sm = ServiceManager({"ports": {"web": 18999}})
    listener = FakeListener()
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    sm.backend_proc = proc
    try:
        failure = sm._await_ready(proc, listener, "tok")
        assert failure and "No answer" in failure      # the caller hears "down"…
        assert not came_up.is_set()
        listener.notify("tok")                          # …and the late answer still lands
        assert came_up.wait(10)
        assert listener.closed
    finally:
        proc.kill()
        proc.wait()


@pytest.mark.parametrize("ends", ["it answers", "the step stops", "the database is silent"])
def test_a_start_at_a_one_time_step_is_no_failed_one(tmp_path, monkeypatch, steps, ends):
    """B-618: a release's step on a large library runs before the backend
    answers anything, for as long as it takes. "Failed to start services" came
    after two minutes of it."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(service_manager, "_READY_PATIENCE_SECONDS", 0.2)
    monkeypatch.setattr(ServiceManager, "_backend_up", lambda self, proc: None)
    steps[:] = [True, True] + {"it answers": [True], "the step stops": [False],
                               "the database is silent": [psycopg2.OperationalError("no connection")]}[ends]
    sm = ServiceManager({"ports": {"web": 18999}})
    listener, said = FakeListener(), []

    def progress(words):
        said.append(words)
        if ends == "it answers" and len(said) == 3:
            listener.notify("tok")
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    sm.backend_proc = proc
    try:
        failure = sm._await_ready(proc, listener, "tok", progress)
        if ends == "it answers":
            assert failure is None and len(said) == 3
        else:
            assert "No answer" in failure and len(said) == 2
        assert set(said) == {"Preparing the database for this version. This can take a while on a large library."}
        if ends == "the step stops":                    # Try again, beside another step
            steps[:] = [True, False]
            assert "No answer" in sm._start_backend(said.append)
            assert said[2:] == ["Waiting for backend to be ready...", said[0]]
    finally:
        proc.kill()
        proc.wait()


def test_the_launcher_asks_of_a_step_what_the_host_agent_asks(monkeypatch):
    """One question, two askers: the host agent's module is Linux's and the
    Mac's. What it says off a real database: tests/test_host_agent.py."""
    from scripts import host_agent
    monkeypatch.setattr(host_agent, "STEPS_FRESH", 120)
    assert backend_serve.STEPS_SQL.split() == host_agent._steps_sql().split()
    assert service_manager._READY_PATIENCE_SECONDS == 120       # asked again before a word is old


@pytest.mark.parametrize("comes_up", [True, False])
def test_try_again_beside_a_backend_that_is_only_late_waits_on_for_it(tmp_path, monkeypatch, comes_up):
    """The panel's button beside a backend minutes into a data migration said
    all was up, and closed the panel. It is never stopped for a press."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(service_manager, "_READY_PATIENCE_SECONDS", 0.3)
    monkeypatch.setattr(ServiceManager, "_backend_up", lambda self, proc: None)
    sm = ServiceManager({"ports": {"web": 18999}})
    listener = FakeListener()
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    sm.backend_proc = proc
    try:
        assert sm._await_ready(proc, listener, "tok")
        said = []
        assert "No answer" in sm._start_backend(said.append)        # still late, and still its own process
        assert said == ["Waiting for backend to be ready..."] and proc.poll() is None
        monkeypatch.setattr(service_manager, "_READY_PATIENCE_SECONDS", 10)
        answers = []
        pressed = threading.Thread(target=lambda: answers.append(sm._start_backend(None)))
        pressed.start()
        listener.notify("tok") if comes_up else proc.kill()
        pressed.join(10)
        assert answers == [None if comes_up else "The backend stopped while starting"]
        assert not comes_up or sm._start_backend(None) is None
    finally:
        proc.kill()
        proc.wait()


def test_a_backend_that_dies_after_its_window_is_not_reported_up(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(service_manager, "_READY_PATIENCE_SECONDS", 0.3)
    came_up = threading.Event()
    monkeypatch.setattr(ServiceManager, "_backend_up",
                        lambda self, proc: came_up.set())
    sm = ServiceManager({"ports": {"web": 18999}})
    listener = FakeListener()
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    sm.backend_proc = proc
    before = set(threading.enumerate())
    assert sm._await_ready(proc, listener, "tok")
    late = next(t for t in set(threading.enumerate()) - before if t.name == "backend-late-ready")
    proc.kill()
    late.join(10)
    assert not late.is_alive() and listener.closed
    assert not came_up.is_set()


def test_the_launchers_backend_takes_no_forwarded_client_address(monkeypatch):
    """uvicorn's proxy headers off, as Docker's entrypoint has them (BACKLOG
    B-109): no request names its own client address."""
    from pathlib import Path
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parent.parent / "backend"))
    import serving
    import uvicorn

    class Built(Exception):
        pass

    made = {}

    def config(*args, **kwargs):
        made.update(kwargs)
        raise Built

    monkeypatch.setattr(uvicorn, "Config", config)
    monkeypatch.setattr(serving, "served", lambda: None)
    monkeypatch.setenv("SAUTIUM_START_TOKEN", "tok")
    monkeypatch.setattr(sys, "argv", ["backend_serve", "18999"])
    with pytest.raises(Built):
        backend_serve.main()
    assert made["proxy_headers"] is False
