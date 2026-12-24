"""The launcher's orphan sweep (desktop/service_manager.py, _free_port,
_stop_left_backends) stops its own backend alone, and never fails a start by
itself.

Before every backend start the launcher stops the backend an earlier launcher
of this data folder left. Until 2026-12-23 it stopped whatever listened on
the web port, another person's program too (B-16); now a program that is no
backend of this node's is named to the owner and left alone. On 2026-10-25 a
Mac's restart failed at that sweep: psutil 7.2.2 on macOS 27 raised
RuntimeError for Xcode's DTServiceHub, a live process of the user's whose
descriptors the kernel would not list — on every read, so every start failed
while it ran. A zombie there raised ZombieProcess, and a process exiting under
the read NoSuchProcess, then ZombieProcess (both seen on that Mac the same
day). Whatever psutil raises for one process, that process is not the orphan;
what the sweep cannot settle, the bind says.

The process table is faked for what a real one cannot be made to do; one
real orphan is found and stopped.
"""

import errno
import logging
import os
import socket
import subprocess
import sys
import types

import psutil
import pytest

from desktop import service_manager
from desktop.service_manager import ServiceManager

PORT = 18999
# An orphan backend is given the launcher's whole stop (the ceiling, desktop/node_stop)
STOP = service_manager._STOP_SECONDS


def _conn(port: int, status: str) -> types.SimpleNamespace:
    return types.SimpleNamespace(status=status, laddr=types.SimpleNamespace(ip="0.0.0.0", port=port))


class FakeProc:
    """One row of the table: its sockets, or what reading them raises, and
    the stops it is sent. `waits` is what each wait() raises in turn (None:
    it returns)."""

    def __init__(self, pid, conns=(), reads=None, name="Python", names=None,
                 stops=None, waits=(), argv=("python", "-m", "http.server"), parent=None):
        self.pid = pid
        self._conns = list(conns)
        self._reads = reads
        self._name, self._names = name, names
        self._stops = stops
        self._waits = list(waits)
        self._argv, self._parent = argv, parent
        self.calls = []

    def cmdline(self):
        if isinstance(self._argv, BaseException):
            raise self._argv
        return list(self._argv)

    def parent(self):
        return self._parent

    def net_connections(self, kind):
        assert kind == "tcp"
        if self._reads is not None:
            raise self._reads
        return self._conns

    def name(self):
        if self._names is not None:
            raise self._names
        return self._name

    def terminate(self):
        self.calls.append("terminate")
        if self._stops is not None:
            raise self._stops

    def kill(self):
        self.calls.append("kill")

    def wait(self, timeout=None):
        self.calls.append(("wait", timeout))
        if self._waits:
            raised = self._waits.pop(0)
            if raised is not None:
                raise raised


@pytest.fixture
def table(monkeypatch):
    """The process table the sweep reads: rows by pid, in order. A row that
    is an exception is a pid gone before its Process could be made."""
    rows = {}

    def process(pid):
        row = rows[pid]
        if isinstance(row, BaseException):
            raise row
        return row
    monkeypatch.setattr(service_manager.psutil, "pids", lambda: list(rows))
    monkeypatch.setattr(service_manager.psutil, "Process", process)
    return rows


@pytest.fixture(autouse=True)
def sm(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    return ServiceManager({"ports": {"web": PORT}})


LISTENING = [_conn(PORT, psutil.CONN_LISTEN)]


def _backend(folder, port=PORT):
    """The command line of a launcher's backend (_start_backend)."""
    return ("Sautium.exe", "-m", "desktop.backend_serve", str(port), str(folder))


def _orphan(pid=300, conns=LISTENING, **kw):
    """A backend of this data folder, its launcher gone."""
    from desktop.config_manager import get_data_dir
    kw.setdefault("argv", _backend(get_data_dir()))
    return FakeProc(pid, conns=conns, **kw)


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records
            if r.name == "desktop.service_manager" and r.levelno == logging.WARNING]


def test_the_orphan_listening_on_the_port_is_stopped_and_waited_for(sm, table, caplog):
    client = FakeProc(100, conns=[_conn(PORT, psutil.CONN_ESTABLISHED)])   # a browser's socket to it
    other = FakeProc(200, conns=[_conn(PORT + 1, psutil.CONN_LISTEN)])
    orphan = _orphan()
    table.update({100: client, 200: other, 300: orphan})
    with caplog.at_level(logging.WARNING):
        sm._stop_left_backends(PORT)
    assert orphan.calls == ["terminate", ("wait", STOP)]
    assert client.calls == other.calls == []
    assert _warnings(caplog) == ["Stopping the backend an earlier launcher left: PID 300 (Python)"]


@pytest.mark.parametrize("raised", [
    # a zombie, as psutil 7.2.2 says for one on macOS 27 — it holds no socket
    psutil.ZombieProcess(150, "sleep", 1),
    # one on Linux: its /proc/<pid>/fd is root's once it has no memory
    psutil.AccessDenied(150, "sleep"),
    # one that ended under the read
    psutil.NoSuchProcess(150),
    # another user's
    psutil.AccessDenied(150, "login"),
    # a live one of the user's whose descriptors the kernel will not list
    RuntimeError("proc_pidinfo(PROC_PIDLISTFDS) 2/2 syscall failed"),
    # an errno psutil passes on as it is
    OSError(errno.EINVAL, "Invalid argument"),
], ids=["zombie-macos", "zombie-linux", "vanished", "another-users", "runtime-error", "os-error"])
def test_a_process_whose_sockets_cannot_be_read_is_not_the_orphan(sm, table, raised):
    orphan = _orphan()
    table.update({150: FakeProc(150, reads=raised), 300: orphan})
    sm._stop_left_backends(PORT)
    assert orphan.calls == ["terminate", ("wait", STOP)]


@pytest.mark.parametrize("raised", [
    psutil.NoSuchProcess(150),
    OSError(errno.EIO, "Input/output error"),
], ids=["vanished", "os-error"])
def test_a_process_that_cannot_be_made_is_not_the_orphan(sm, table, raised):
    """Gone between the table and its Process, or unreadable from the
    start (macOS's kinfo read passes on an errno)."""
    orphan = _orphan()
    table.update({150: raised, 300: orphan})
    sm._stop_left_backends(PORT)
    assert orphan.calls == ["terminate", ("wait", STOP)]


def test_a_sweep_that_reads_no_process_says_so_once(sm, table, caplog):
    """pid 0 — macOS answers its read with no syscall at all — and the
    launcher itself are read on every system: neither can be the orphan,
    and a sweep that read only them read nothing."""
    table.update({pid: FakeProc(pid, reads=RuntimeError("proc_pidinfo(PROC_PIDLISTFDS) 2/2 syscall failed"))
                  for pid in (1, 2, 3)})
    table.update({0: FakeProc(0), os.getpid(): FakeProc(os.getpid())})
    with caplog.at_level(logging.WARNING):
        sm._stop_left_backends(PORT)
    assert _warnings(caplog) == [f"Orphan sweep: no process's sockets could be read — "
                                 f"nothing on port {PORT} was checked"]


@pytest.mark.parametrize("raised", [RuntimeError("no PIDs found"), OSError(errno.ENOMEM, "Cannot allocate memory")],
                         ids=["runtime-error", "os-error"])
def test_a_process_table_that_cannot_be_read_says_so_and_the_start_goes_on(sm, monkeypatch, caplog, raised):
    def pids():
        raise raised
    monkeypatch.setattr(service_manager.psutil, "pids", pids)
    with caplog.at_level(logging.WARNING):
        sm._stop_left_backends(PORT)
    assert _warnings(caplog) == [f"Orphan sweep: the process table could not be read ({raised!r}) — "
                                 f"nothing on port {PORT} was checked"]


def test_an_orphan_that_outlives_its_terminate_is_killed_and_waited_for(sm, table):
    orphan = _orphan(waits=[psutil.TimeoutExpired(5, 300)])
    table[300] = orphan
    sm._stop_left_backends(PORT)
    assert orphan.calls == ["terminate", ("wait", STOP), "kill", ("wait", 5)]


@pytest.mark.parametrize("how, calls, said", [
    # one above this launcher's integrity level: a terminate is refused
    (dict(stops=psutil.AccessDenied(300, "Sautium.exe")), ["terminate"], True),
    # one that outlives its kill too
    (dict(waits=[psutil.TimeoutExpired(5, 300), psutil.TimeoutExpired(5, 300)]),
     ["terminate", ("wait", STOP), "kill", ("wait", 5)], True),
    # an errno psutil passes on as it is: Windows' TerminateProcess, its wait
    (dict(stops=OSError(errno.EIO, "TerminateProcess")), ["terminate"], True),
    (dict(waits=[OSError(errno.EIO, "WaitForSingleObject")]), ["terminate", ("wait", STOP)], True),
    # one that ended by itself between the read and the stop: nothing to say
    (dict(stops=psutil.NoSuchProcess(300)), ["terminate"], False),
], ids=["refused", "unkillable", "terminate-os-error", "wait-os-error", "ended"])
def test_an_orphan_that_cannot_be_stopped_is_named_and_the_sweep_goes_on(sm, table, caplog, how, calls, said):
    orphan = _orphan(**how)
    second = _orphan(pid=400)       # on another address of the same port
    table.update({300: orphan, 400: second})
    with caplog.at_level(logging.WARNING):
        strangers = sm._stop_left_backends(PORT)
    assert orphan.calls == calls
    assert second.calls == ["terminate", ("wait", STOP)]
    not_stopped = [line for line in _warnings(caplog) if " not stopped: " in line]
    assert [line.startswith("Orphan PID 300 not stopped: ") for line in not_stopped] == ([True] if said else [])
    assert strangers == ([orphan] if said else [])


@pytest.mark.parametrize("raised", [
    psutil.NoSuchProcess(300),                       # it ended after its sockets were read
    psutil.AccessDenied(300),
    OSError(errno.EIO, "Input/output error"),
    RuntimeError("proc_pidpath() syscall failed"),
    SystemError("returned a result with an exception set"),   # macOS, a long name's cmdline
], ids=["vanished", "denied", "os-error", "runtime-error", "system-error"])
def test_an_orphan_whose_name_cannot_be_read_is_stopped_all_the_same(sm, table, caplog, raised):
    orphan = _orphan(names=raised)
    table[300] = orphan
    with caplog.at_level(logging.WARNING):
        sm._stop_left_backends(PORT)
    assert orphan.calls == ["terminate", ("wait", STOP)]
    assert _warnings(caplog) == ["Stopping the backend an earlier launcher left: PID 300"]


def test_a_program_that_is_no_backend_of_ours_is_named_and_left_alone(sm, table, monkeypatch, tmp_path):
    """B-16: the sweep once stopped whatever listened on the port."""
    theirs = FakeProc(200, conns=LISTENING, name="nginx.exe")
    another_node = FakeProc(210, conns=LISTENING, name="Sautium.exe", argv=_backend(tmp_path / "another"))
    unreadable = FakeProc(220, conns=LISTENING, argv=psutil.AccessDenied(220))
    table.update({200: theirs, 210: another_node, 220: unreadable})
    assert sm._free_port(PORT) == (
        "Port 18999 is used by another program: 200 (nginx.exe), 210 (Sautium.exe), 220 (Python). "
        "Close it, or choose another port in Settings & Tools.")
    assert theirs.calls == another_node.calls == unreadable.calls == []


def test_an_orphan_that_does_not_listen_yet_is_stopped_too(sm, table):
    """Killed between its spawn and its bind, a launcher leaves a backend at
    its migrations and imports: on this node's database, on no port."""
    orphan = _orphan(conns=[])
    table[300] = orphan
    assert sm._stop_left_backends(PORT) == []
    assert orphan.calls == ["terminate", ("wait", STOP)]


def test_this_launchers_own_backend_is_no_orphan(sm, table):
    own = _orphan()
    table[300] = own
    sm.backend_proc = types.SimpleNamespace(pid=300)
    assert sm._stop_left_backends(PORT) == [] and own.calls == []


@pytest.mark.parametrize("conns, parent, stopped", [
    (LISTENING, None, True),                                                                # its launcher is gone
    (LISTENING, FakeProc(1, argv=("/sbin/launchd",)), True),                                # and it was handed on
    (LISTENING, FakeProc(90, argv=("/x/python3", "-m", "desktop")), False),                 # another's, alive
    ([], None, False),                                                                      # not known to be ours
], ids=["orphan", "handed-on", "owned", "elsewhere"])
def test_a_backend_an_older_release_started_names_no_folder(sm, table, conns, parent, stopped):
    old = FakeProc(300, conns=conns, argv=_backend("x")[:-1], parent=parent)
    table[300] = old
    strangers = sm._stop_left_backends(PORT)
    assert bool(old.calls) is stopped
    assert strangers == ([old] if conns and not stopped else [])


@pytest.fixture
def listener():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        yield s.getsockname()[1]


def test_a_port_held_by_what_cannot_be_read_is_said_before_the_backend_is_spawned(sm, table, listener):
    """Another account's program on a Mac: its sockets are not this one's to
    read, and the bind is."""
    table[200] = FakeProc(200, reads=psutil.AccessDenied(200))
    assert sm._free_port(listener) == (f"Port {listener} is used by another program. "
                                       "Close it, or choose another port in Settings & Tools.")


def test_a_free_port_is_free(sm, table):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert sm._free_port(port) is None


def test_a_port_that_is_taken_ends_the_start_with_whose_it_is(sm, listener, monkeypatch):
    """This very process listens on it: found by a real table, never stopped.
    The start ends there, its reason on the window's panel."""
    monkeypatch.setattr(service_manager.os, "getpid", lambda: 0)
    monkeypatch.setattr(ServiceManager, "_ensure_backend_deps", lambda *a: pytest.fail("the start went on"))
    sm.config = {"ports": {"web": listener}}
    said = []
    sm.on_backend_state = lambda *state: said.append(state)
    assert sm.start_backend() is False
    [(up, status, detail)] = said
    assert not up and status == "Failed to start services"
    assert detail.startswith(f"Port {listener} is used by another program: ")


def test_a_real_orphan_is_found_by_its_command_line_stopped_and_reaped(sm):
    """psutil's own table on this machine — on a Mac with Xcode running, the
    process the sweep failed on is in it."""
    from desktop.config_manager import get_data_dir
    orphan = subprocess.Popen(
        [sys.executable, "-c", "import socket, sys, time\n"
         "s = socket.socket(); s.bind(('127.0.0.1', 0)); s.listen()\n"
         "print(s.getsockname()[1], flush=True); time.sleep(60)",
         "-m", "desktop.backend_serve", str(PORT), str(get_data_dir())],
        stdout=subprocess.PIPE, text=True)
    try:
        port = int(orphan.stdout.readline())
        assert sm._free_port(port) is None
        # waited for by the sweep itself: reaped, no zombie left of it
        assert orphan.poll() is not None
        assert not psutil.pid_exists(orphan.pid)
        with socket.socket() as s:
            s.bind(("127.0.0.1", port))
    finally:
        if orphan.poll() is None:
            orphan.kill()
            orphan.wait()
