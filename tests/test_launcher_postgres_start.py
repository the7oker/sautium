"""The launcher's PostgreSQL start (desktop/service_manager._start_postgres).

A database that cannot be set up stops the start with its reason: migration
001 needs pgvector on every node, and create_database creates it (B-509). A
server is waited for until it takes connections, whoever started it: one that
crashed and is recovering runs, and answers every login "not yet" (57P03) —
never a reason a person is shown. Whether it is ours that runs is one rule
(db_init._running_postmaster), asked at every place that asks. The settings'
port is where it runs: one that runs at another moves there, and a new node's
is one that is free (Q1 of PRECHECK-2). The server here is a stand-in on
loopback that speaks the start of PostgreSQL's protocol. On Windows,
pgvector's own download comes before any of it (FIRST-RUN-1)."""

import socket
import struct
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import psutil
import psycopg2
import pytest

from desktop import config_manager, db_init, node_backup, utils
from desktop.service_manager import ServiceManager
from tests.power_cut import zeros

SSL_REQUEST, GSSENC_REQUEST = 80877103, 80877104


class StandInServer:
    """Answers its first `not_yet` logins as a server in recovery does
    (57P03), then refuses the password as a server that is up does (28P01)."""

    def __init__(self, not_yet: int):
        self.not_yet = not_yet
        self.answers = []
        self.closing = False
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.closing = True
        socket.create_connection(("127.0.0.1", self.port)).close()   # wakes its accept()
        self.thread.join(5)
        self.sock.close()

    def _serve(self) -> None:
        while True:
            conn, _ = self.sock.accept()
            if self.closing:
                conn.close()
                return
            with conn:
                try:
                    self._answer(conn)
                except ConnectionError:
                    pass                        # that client gave up; the next one is answered

    def _answer(self, conn: socket.socket) -> None:
        while True:
            length, code = struct.unpack("!ii", _recv(conn, 8))
            if code not in (SSL_REQUEST, GSSENC_REQUEST):
                _recv(conn, length - 8)
                break
            conn.sendall(b"N")
        if len(self.answers) < self.not_yet:
            code, message = "57P03", "the database system is starting up"
        else:
            code, message = "28P01", 'password authentication failed for user "postgres"'
        self.answers.append(code)
        fields = b"".join(tag + text.encode() + b"\0" for tag, text in (
            (b"S", "FATAL"), (b"V", "FATAL"), (b"C", code), (b"M", message))) + b"\0"
        conn.sendall(b"E" + struct.pack("!i", len(fields) + 4) + fields)


class Postmaster:
    """Our server's process, alive for `lives` looks at it, each at once."""
    pid = 4242

    def __init__(self, lives=None):
        self.lives, self.looks = lives, 0

    def wait(self, timeout=None):
        self.looks += 1
        if self.lives is None or self.looks <= self.lives:
            raise psutil.TimeoutExpired(timeout, self.pid)


def _recv(conn: socket.socket, n: int) -> bytes:
    data = b""
    while len(data) < n:
        chunk = conn.recv(n - len(data))
        if not chunk:
            raise ConnectionError("the client went away")
        data += chunk
    return data


@pytest.fixture
def start(tmp_path, monkeypatch):
    """A start of the launcher's PostgreSQL that finds it already running;
    the steps around the database are stubbed."""
    monkeypatch.setattr(db_init, "ensure_postgres", lambda *a, **k: None)
    monkeypatch.setattr(db_init, "get_pg_bin_dir", lambda *a, **k: tmp_path)
    monkeypatch.setattr(db_init, "initialize_cluster", lambda *a, **k: None)
    monkeypatch.setattr(db_init, "cluster_made", lambda: True)
    monkeypatch.setattr(db_init, "_running_postmaster", lambda data_dir: Postmaster())
    monkeypatch.setattr(db_init, "await_closing", lambda progress_cb=None: None)
    monkeypatch.setattr(db_init, "settle_password", lambda config, port: None)
    monkeypatch.setattr(db_init, "settle_engine", lambda *a, **k: None)
    monkeypatch.setattr(db_init, "run_migrations", lambda *a, **k: 0)
    monkeypatch.setattr(ServiceManager, "_wait_for_postgres", lambda self, password, port: True)
    servers = []

    def run(server: StandInServer, progress: list):
        servers.append(server)
        monkeypatch.setattr(db_init, "running_port", lambda: server.port)
        sm = ServiceManager({"ports": {"web": 18999, "postgres": server.port}, "postgres_password": "pw"})
        run.managers.append(sm)
        return sm._start_postgres(progress.append)

    run.managers = []
    yield run
    for server in servers:
        server.close()
        assert not server.thread.is_alive()


def test_a_server_still_recovering_is_waited_for_and_never_a_reason(start, monkeypatch):
    """However long it recovers, as long as it lives and says so: given up on
    after 30 tries, it began again from the start at the next one (until
    2026-12-23)."""
    server = StandInServer(not_yet=45)
    set_up = []
    monkeypatch.setattr(db_init, "create_database",
                        lambda *a, **k: set_up.append(list(server.answers)))
    progress = []

    assert start(server, progress) is None
    assert set_up == [["57P03"] * 45 + ["28P01"]]
    assert progress.count(db_init.RECOVERING) == 1


def test_a_database_that_cannot_be_set_up_stops_the_start(start, monkeypatch):
    def no_vector(*a, **k):
        raise psycopg2.errors.FeatureNotSupported('extension "vector" is not available')

    monkeypatch.setattr(db_init, "create_database", no_vector)
    monkeypatch.setattr(db_init, "run_migrations",
                        lambda *a, **k: pytest.fail("migrations ran past the failed setup"))

    assert start(StandInServer(not_yet=0), []) == (
        'The database could not be set up: extension "vector" is not available')


@pytest.mark.parametrize("settled, offered", [
    (node_backup.Settled(True, "It was finished"), False), (node_backup.Settled(False, "It was undone"), True),
    (None, True)], ids=["finished", "undone", "nothing found"])
def test_the_set_ups_backup_is_offered_unless_this_start_finished_its_restore(
        start, tmp_path, monkeypatch, settled, offered):
    """A restore cut in its swap is finished by the next start, which said so
    — and beside it the window offered the same backup as not restored. The
    start here stops after that step: the next one finds nothing to finish."""
    from desktop import config_manager
    for name in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "APPDATA", "LOCALAPPDATA"):
        monkeypatch.setenv(name, str(tmp_path / name))
    monkeypatch.setattr(db_init, "create_database", lambda *a, restored, **k: (
        restored() if settled and settled.finished else None))
    monkeypatch.setattr(db_init, "run_migrations", lambda *a, **k: pytest.fail("not reached"))
    monkeypatch.setattr(db_init, "settle_engine", lambda *a, **k: "PostgreSQL does not accept connections")
    config_manager.save_config({"restore_pending": "/b.sbk"})
    run, real = [], ServiceManager.__init__
    monkeypatch.setattr(ServiceManager, "__init__", lambda self, config: real(
        self, {**config, "restore_pending": "/b.sbk"}))
    assert start(StandInServer(not_yet=0), run) == "PostgreSQL does not accept connections"
    kept = config_manager.load_config()
    assert kept["restore_pending"] == ("/b.sbk" if offered else "")
    launcher = pytest.importorskip("desktop.launcher")
    from desktop import restore
    dialogs = []
    monkeypatch.setattr(restore, "RestoreDialog", lambda parent, **kw: dialogs.append(kw["unfinished"]))
    window = types.SimpleNamespace(config=kept, _restore_offered=False, _restore_from_backup=None,
                                   _forget_unfinished_restore=None)
    launcher.LauncherApp._offer_unfinished_restore(window)
    assert dialogs == ([Path("/b.sbk")] if offered else [])


def test_a_database_that_cannot_be_fitted_to_the_engine_stops_the_start(start, monkeypatch):
    def refused(*a, **k):
        raise psycopg2.errors.QueryCanceled("canceling statement due to lock timeout\n")

    monkeypatch.setattr(db_init, "create_database", lambda *a, **k: None)
    monkeypatch.setattr(db_init, "settle_engine", refused)
    monkeypatch.setattr(db_init, "run_migrations",
                        lambda *a, **k: pytest.fail("migrations ran past the failed step"))

    assert start(StandInServer(not_yet=0), []) == (
        "The database could not be set up: canceling statement due to lock timeout")


def test_the_move_off_homebrew_is_said_once_even_when_the_start_stops_after_it(start, monkeypatch):
    """The move is done once ensure_postgres returns: said with the start's
    notes whether this start comes up or the launcher's next one does."""
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(db_init, "moving_from_homebrew", lambda: True)
    monkeypatch.setattr(db_init, "create_database", lambda *a, **k: None)
    monkeypatch.setattr(db_init, "settle_engine", lambda *a, **k: "The database didn't start: why")
    assert start(StandInServer(not_yet=0), []) == "The database didn't start: why"
    [sm] = start.managers
    assert sm.take_start_notes() == ["The database now runs on Sautium's own PostgreSQL. Homebrew's "
                                     "postgresql@18 and pgvector are no longer used by Sautium."]
    assert sm.take_start_notes() == []


def test_the_rebuild_sweeps_a_backend_an_earlier_launcher_left_never_its_own(start, monkeypatch):
    swept = []
    monkeypatch.setattr(ServiceManager, "_stop_left_backends", lambda self, port: swept.append(port))
    monkeypatch.setattr(db_init, "create_database", lambda *a, **k: None)

    def rebuild(*a, before_rebuild, **k):
        before_rebuild()

    monkeypatch.setattr(db_init, "settle_engine", rebuild)
    assert start(StandInServer(not_yet=0), []) is None
    assert swept == [18999]

    sm = start.managers[0]
    sm.backend_proc = types.SimpleNamespace(poll=lambda: None)
    assert sm._start_postgres(None) is None
    assert swept == [18999]


def _pgvector_zip(path):
    import zipfile
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("pgvector/lib/vector.dll", b"MZ")
        zf.writestr("pgvector/share/extension/vector--0.8.1.sql", b"-- vector")
        zf.writestr("pgvector/share/extension/vector.control", b"default_version = '0.8.1'")


def test_windows_pgvector_not_downloaded_stops_the_start_and_is_fetched_at_the_next(
        tmp_path, monkeypatch):
    """Windows' portable PostgreSQL has no pgvector of its own: its download
    is asked at every start until its control file is in place, and one that
    fails stops the start with a line a person can act on, before the cluster
    is touched — never a node that comes up to fail at CREATE EXTENSION."""
    import types
    import urllib.error

    from desktop import service_manager, utils

    monkeypatch.setattr(service_manager, "sys", types.SimpleNamespace(platform="win32"))
    monkeypatch.setattr(utils, "get_project_root", lambda: tmp_path)
    (tmp_path / "pgsql" / "lib").mkdir(parents=True)
    monkeypatch.setattr(db_init, "ensure_postgres", lambda *a, **k: None)
    reached = []
    monkeypatch.setattr(db_init, "initialize_cluster", lambda *a, **k: reached.append("cluster"))
    monkeypatch.setattr(db_init, "cluster_made", lambda: True)
    monkeypatch.setattr(db_init, "start_postgres", lambda port: True)
    monkeypatch.setattr(db_init, "wait_until_accepting", lambda *a, **k: True)
    monkeypatch.setattr(db_init, "settle_password", lambda config, port: None)
    monkeypatch.setattr(db_init, "create_database", lambda *a, **k: reached.append("database"))
    monkeypatch.setattr(db_init, "settle_engine", lambda *a, **k: None)
    monkeypatch.setattr(db_init, "run_migrations", lambda *a, **k: 0)
    monkeypatch.setattr(ServiceManager, "_wait_for_postgres", lambda self, password, port: True)
    asked = []

    def offline(name, dest, progress=None):
        asked.append(name)
        raise urllib.error.URLError("getaddrinfo failed")

    monkeypatch.setattr(db_init, "fetch", offline)
    sm = ServiceManager({"ports": {"web": 18999, "postgres": 5999}, "postgres_password": "pw"})

    said = sm._start_postgres(None)
    assert said.startswith("pgvector, the database's search extension, did not download (")
    assert said.endswith("check the internet connection, then press Try Again.")
    assert asked == ["pgvector"] and reached == []
    ext = tmp_path / "pgsql" / "share" / "extension"
    assert not (ext / "vector.control").exists()

    def online(name, dest, progress=None):
        asked.append(name)
        _pgvector_zip(dest)
        return dest

    monkeypatch.setattr(db_init, "fetch", online)
    assert sm._start_postgres(None) is None
    assert asked == ["pgvector", "pgvector"] and reached == ["cluster", "database"]
    assert (tmp_path / "pgsql" / "lib" / "vector.dll").exists()
    assert (ext / "vector.control").exists() and (ext / "vector--0.8.1.sql").exists()
    assert not (tmp_path / "_pgvector_download.zip").exists()

    monkeypatch.setattr(db_init, "fetch", lambda *a, **k: pytest.fail("pgvector fetched again"))
    assert sm._start_postgres(None) is None


# -- is it our server that runs ----------------------------------------------------------

@pytest.fixture
def data(tmp_path, monkeypatch):
    """A data folder, and pg_ctl as a program that notes how it was called."""
    folder = tmp_path / "pgdata"
    folder.mkdir()
    (folder / "postgresql.conf").write_text("")
    pg_ctl = tmp_path / "bin" / "pg_ctl"
    pg_ctl.parent.mkdir()
    pg_ctl.write_text(f"#!/bin/sh\necho \"$@\" >> {tmp_path / 'called'}\n")
    pg_ctl.chmod(0o755)
    monkeypatch.setattr(db_init, "get_pg_data_dir", lambda: folder)
    monkeypatch.setattr(db_init, "get_pg_bin_dir", lambda *a, **k: pg_ctl.parent)
    monkeypatch.setattr(db_init, "_ensure_conf_settings", lambda data_dir: None)
    return folder


def _called(data) -> list:
    log = data.parent / "called"
    return [line.split()[0] for line in log.read_text().splitlines()] if log.exists() else []


@pytest.fixture
def alive():
    started = []

    def run(*words):
        started.append(subprocess.Popen(words or ("sleep", "60")))
        return started[-1]
    yield run
    for process in started:
        process.kill()
        process.wait()


def _pid_file(data, pid, started, status="ready"):
    (data / "postmaster.pid").write_text(
        "\n".join([str(pid), str(data), str(int(started)), "5999", "", "127.0.0.1", "  1 2", status, ""]))


@pytest.mark.skipif(sys.platform == "win32", reason="pg_ctl is stood in for by a shell script")
def test_a_pid_file_whose_number_is_another_programs_now_is_no_running_server(data, alive):
    """After a power cut the file stays, and its number is somebody's: every
    start took that for the database, and Quit signalled the stranger (until
    2026-12-23)."""
    other = alive()
    _pid_file(data, other.pid, time.time() - 86400)
    assert not db_init.is_postgres_running()
    assert db_init.stop_postgres() is True and _called(data) == [] and other.poll() is None
    assert db_init.start_postgres(5999) is False            # the stand-in starts nothing
    assert _called(data) == ["start"] and not (data / "postmaster.pid").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="pg_ctl is stood in for by a shell script")
def test_a_port_another_program_holds_is_said_by_its_number(data, monkeypatch):
    """Another PostgreSQL on it answered the wait as if it were ours (until
    2026-12-23)."""
    for step in ("ensure_postgres", "initialize_cluster"):
        monkeypatch.setattr(db_init, step, lambda *a, **k: None)
    monkeypatch.setattr(db_init, "cluster_made", lambda: True)
    stranger = StandInServer(not_yet=0)
    try:
        sm = ServiceManager({"ports": {"web": 18999, "postgres": stranger.port}})
        assert sm._start_postgres(None) == (f"Port {stranger.port} is used by another program. Close it, or choose "
                                            "another port in Settings & Tools.")
        assert stranger.answers == []
    finally:
        stranger.close()


@pytest.mark.skipif(sys.platform == "win32", reason="pg_ctl is stood in for by a shell script")
def test_our_server_is_known_through_a_stepped_clock(data, alive):
    """A pid file taken from a live server ends it: one started on this very
    folder is ours whatever its times say."""
    server = alive(sys.executable, "-c", "import time; time.sleep(60)", "-D", str(data))
    for started in (time.time(), time.time() - 86400):
        _pid_file(data, server.pid, started)
        assert db_init.is_postgres_running() and db_init.start_postgres(5999) is True
    assert _called(data) == [] and (data / "postmaster.pid").exists()
    assert db_init.stop_postgres() is True and _called(data) == ["stop"]


@pytest.mark.skipif(sys.platform == "win32", reason="pg_ctl is stood in for by a shell script")
def test_settings_a_power_cut_left_as_zeros_are_made_again_at_a_start(data, monkeypatch):
    """A node of 0.3.25 or before whose light went out as its cluster was
    made: PostgreSQL ended at each start, and only the person could mend it."""
    monkeypatch.setattr(db_init, "_pg_memory_tier", lambda: "")
    for name in ("postgresql.conf", "pg_hba.conf"):
        (data / name).write_text("# initdb's\n" * 400)
        zeros(data / name)
    db_init.start_postgres(5999)                # the stand-in starts nothing
    assert _called(data) == ["start"]
    made = {name: (data / name).read_bytes() for name in ("postgresql.conf", "pg_hba.conf")}
    assert b"max_connections" in made["postgresql.conf"] and b"127.0.0.1/32" in made["pg_hba.conf"]
    assert not any(b"\0" in conf for conf in made.values())
    db_init.start_postgres(5999)
    assert made == {name: (data / name).read_bytes() for name in made}


def test_a_server_that_ends_while_it_recovers_ends_the_wait(monkeypatch, tmp_path):
    monkeypatch.setattr(db_init, "get_pg_data_dir", lambda: tmp_path)
    postmaster = Postmaster(lives=3)
    monkeypatch.setattr(db_init, "_running_postmaster", lambda data_dir: postmaster)
    server = StandInServer(not_yet=1000)
    try:
        assert db_init.wait_until_accepting(server.port) is False
    finally:
        server.close()
    assert len(server.answers) == 4


def test_a_server_that_says_nothing_has_its_time_and_no_more(monkeypatch, tmp_path):
    monkeypatch.setattr(db_init, "get_pg_data_dir", lambda: tmp_path)
    postmaster = Postmaster()
    monkeypatch.setattr(db_init, "_running_postmaster", lambda data_dir: postmaster)
    with socket.socket() as nobody:
        nobody.bind(("127.0.0.1", 0))
        said = []
        assert db_init.wait_until_accepting(nobody.getsockname()[1], said.append) is False
    assert postmaster.looks == 30 and said == []


@pytest.mark.skipif(sys.platform == "win32", reason="pg_ctl is stood in for by a shell script")
def test_a_server_on_its_way_out_is_waited_for_to_its_end(data, alive):
    server = alive()
    started = psutil.Process(server.pid).create_time()
    said = []
    _pid_file(data, server.pid, started)
    db_init.await_closing(said.append)
    assert said == []                                       # one that runs is not waited for
    _pid_file(data, server.pid, started, status="stopping")
    ended = threading.Timer(0.3, server.kill)
    ended.start()
    db_init.await_closing(said.append)
    assert said == [db_init.CLOSING] and server.poll() is not None


def test_a_slow_stop_is_an_answer_never_an_exception(monkeypatch, tmp_path):
    """The launcher's 30 s ended before pg_ctl's own 60, as an exception that
    ended the stop of everything after it (until 2026-12-23)."""
    asked = []
    monkeypatch.setattr(db_init, "get_pg_data_dir", lambda: tmp_path)
    monkeypatch.setattr(db_init, "get_pg_bin_dir", lambda *a, **k: tmp_path)
    monkeypatch.setattr(db_init, "_running_postmaster", lambda data_dir: Postmaster())

    def slow(cmd, env=None, timeout=60):
        asked.append((int(cmd[cmd.index("-t") + 1]), timeout))
        raise subprocess.TimeoutExpired(cmd, timeout)
    monkeypatch.setattr(db_init, "_run_pg_cmd", slow)
    assert db_init.stop_postgres() is False
    assert "(no answer in 120 s)" in db_init._stop_on_data_dir(tmp_path)
    assert len(asked) == 2 and all(60 < waits < limit for waits, limit in asked)


# -- the port it runs at -----------------------------------------------------------------

# pg_ctl with a server behind it: `start` leaves a process and its
# postmaster.pid, at the port asked for; `stop` ends it
_PG_CTL = """
import os, re, subprocess, sys, time
words = sys.argv[1:]
data = words[words.index("-D") + 1]
pid_file = os.path.join(data, "postmaster.pid")
with open({called!r}, "a") as f:
    print(*words, file=f)
if words[0] == "stop":
    os.kill(int(open(pid_file).readline()), 9)
    os.unlink(pid_file)
else:
    server = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)", "-D", data])
    port = re.search(r"-p (\\d+)", words[words.index("-o") + 1]).group(1)
    with open(pid_file, "w") as f:
        f.write("\\n".join([str(server.pid), data, str(int(time.time())), port, "", "127.0.0.1", "  1 2", "ready", ""]))
"""


@pytest.fixture
def standing(data, monkeypatch):
    """A node that stands, its server a process pg_ctl started: (its service
    manager, what the backend was started on, what the window was told)."""
    program = data.parent / "pg_ctl.py"
    program.write_text(_PG_CTL.format(called=str(data.parent / "called")))
    (data.parent / "bin" / "pg_ctl").write_text(f'#!/bin/sh\nexec {sys.executable} {program} "$@"\n')
    for step in ("ensure_postgres", "initialize_cluster", "settle_password", "settle_engine", "create_database"):
        monkeypatch.setattr(db_init, step, lambda *a, **k: None)
    monkeypatch.setattr(db_init, "cluster_made", lambda: True)
    monkeypatch.setattr(db_init, "run_migrations", lambda *a, **k: 0)
    asked, started, told = [], [], []
    monkeypatch.setattr(db_init, "wait_until_accepting",
                        lambda port, progress_cb: asked.append(port) or port == db_init.running_port())
    monkeypatch.setattr(ServiceManager, "_wait_for_postgres", lambda self, password, port: True)
    monkeypatch.setattr(ServiceManager, "start_backend",
                        lambda self, cb=None: started.append((self.ports["postgres"], db_init.running_port())) or True)
    sm = ServiceManager({"ports": {"web": 18999, "postgres": _free_port()}, "postgres_password": "pw"})
    sm.on_backend_state = lambda up, status, detail: told.append((up, detail))
    yield sm, started, told
    db_init.stop_postgres()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.skipif(sys.platform == "win32", reason="pg_ctl is stood in for by a script")
def test_a_port_changed_on_a_node_that_runs_moves_the_database_there(standing, data):
    """Save restarted the backend alone, on a port where no database was; and
    Try Again then found the server on its data folder, still at the old port,
    and waited 31 s at the new one, every time until Sautium was quit (until
    2026-12-25)."""
    sm, started, told = standing
    first = sm.ports["postgres"]
    assert sm.start_all() and db_init.running_port() == first and _called(data) == ["start"]

    assert sm.restart() and _called(data) == ["start"]               # the web port's change: the server stays
    new = _free_port()
    sm.config = {**sm.config, "ports": {**sm.ports, "postgres": new}}
    assert sm.restart()
    assert db_init.running_port() == new and _called(data) == ["start", "stop", "start"]

    again = _free_port()
    sm.config = {**sm.config, "ports": {**sm.ports, "postgres": again}}
    assert sm.start_all() and db_init.running_port() == again         # Try Again's own way
    assert started == [(first, first), (first, first), (new, new), (again, again)] and told == []


@pytest.mark.skipif(sys.platform == "win32", reason="pg_ctl is stood in for by a script")
def test_the_advice_of_a_taken_port_is_followed_by_save(standing, data, monkeypatch):
    """No server runs, its port another program's: another port and Save, and
    the database starts — before, "The database does not answer"."""
    sm, started, told = standing
    start = db_init.start_postgres
    stranger = StandInServer(not_yet=0)
    try:
        monkeypatch.setattr(db_init, "start_postgres", lambda port: port != stranger.port and start(port))
        sm.config = {**sm.config, "ports": {**sm.ports, "postgres": stranger.port}}
        said = f"Port {stranger.port} is used by another program. Close it, or choose another port in Settings & Tools."
        assert sm.start_all() is False and told == [(False, said)] and started == []
        assert sm.restart() is False and told == [(False, said)] * 2         # Save with the port as it was
        new = _free_port()
        sm.config = {**sm.config, "ports": {**sm.ports, "postgres": new}}
        assert sm.restart() and db_init.running_port() == new and started == [(new, new)]
    finally:
        stranger.close()


def test_a_typed_port_is_a_number_a_server_can_listen_on():
    assert [utils.read_port(typed) for typed in ("1", " 15432 ", "65535")] == [1, 15432, 65535]
    for typed in ("0", "65536", "-1", "", "18000a", "18000.5"):
        with pytest.raises(ValueError):
            utils.read_port(typed)


def test_settings_saved_under_a_start_wait_for_its_end(monkeypatch):
    """Two starts beside each other, the second moving the first one's
    server away: the first said "down" of a node that was up."""
    sm = ServiceManager({"ports": {"web": 18999, "postgres": 15999}, "postgres_password": "pw"})
    entered, let, order = threading.Event(), threading.Event(), []

    def recovering(progress_cb):
        order.append(("in", sm.ports["postgres"]))
        entered.set()
        assert let.wait(10)
        order.append("out")
    monkeypatch.setattr(sm, "_start_postgres", recovering)
    monkeypatch.setattr(sm, "start_backend", lambda cb=None: True)
    monkeypatch.setattr(sm, "stop_backend", lambda: order.append("stop"))
    monkeypatch.setattr(db_init, "running_port", lambda: 15999)
    first = threading.Thread(target=sm.start_all)
    first.start()
    assert entered.wait(10)
    sm.config = {**sm.config, "ports": {**sm.ports, "postgres": 16001}}
    second = threading.Thread(target=sm.restart)
    second.start()
    second.join(0.2)
    assert second.is_alive() and order == [("in", 15999)]
    let.set()
    for thread in (first, second):
        thread.join(10)
    assert order == [("in", 15999), "out", "stop", ("in", 16001), "out"]


# -- a new node's ports ------------------------------------------------------------------

@pytest.fixture
def taken():
    """Ports another program listens on: `taken(host)` gives one, with the
    next one free."""
    held = []

    def take(host):
        for _ in range(50):
            s = socket.create_server((host, 0))
            held.append(s)
            port = s.getsockname()[1]
            if port < 65000 and utils._bind_error(port + 1, "0.0.0.0") is None:
                return port
        raise AssertionError("no port with a free one after it")
    yield take
    for s in held:
        s.close()


@pytest.fixture
def new_node(tmp_path, monkeypatch):
    """A launcher's folders, empty, and its settings as a first run has them."""
    for name in ("XDG_CONFIG_HOME", "APPDATA", "XDG_DATA_HOME", "LOCALAPPDATA"):
        monkeypatch.setenv(name, str(tmp_path / name))
    return config_manager.load_config()


def test_a_new_node_takes_ports_that_are_free_and_keeps_them(new_node, taken):
    """A second account of one computer: each of the first one's servers holds
    a port that every install begins with."""
    held = {"postgres": taken("127.0.0.1"), "web": taken("0.0.0.0"), "media": taken("0.0.0.0")}
    new_node["ports"].update(held, gena=held["media"] + 1)
    db_init.settle_ports(new_node)
    ports = new_node["ports"]
    assert (ports["postgres"], ports["web"]) == (held["postgres"] + 1, held["web"] + 1)
    assert ports["gena"] == held["media"] + 1 and ports["media"] > ports["gena"]          # two servers, two ports
    assert config_manager.load_config()["ports"] == ports
    before = config_manager.get_config_path().stat().st_mtime_ns
    db_init.settle_ports(new_node)
    assert new_node["ports"] == ports and config_manager.get_config_path().stat().st_mtime_ns == before


def test_a_port_none_can_be_had_for_stays_and_its_start_says_why(new_node, monkeypatch):
    monkeypatch.setattr(utils, "_bind_error", lambda port, host: OSError(13, "Permission denied"))
    before = dict(new_node["ports"])
    db_init.settle_ports(new_node)
    assert new_node["ports"] == before


@pytest.mark.parametrize("runs", [False, True], ids=["nothing runs", "a cut set-up's server runs"])
def test_the_set_up_starts_the_database_at_a_free_port(new_node, taken, monkeypatch, runs):
    """It named a port and Settings & Tools, which its window has not (until
    2026-12-25). A server of a set-up cut short is ours at its port."""
    monkeypatch.setattr(db_init, "IS_WINDOWS", False)
    monkeypatch.setattr(db_init, "IS_MACOS", False)
    for step in ("initialize_cluster", "await_closing", "settle_password", "settle_engine", "create_database",
                 "run_migrations"):
        monkeypatch.setattr(db_init, step, lambda *a, **k: None)
    monkeypatch.setattr(db_init, "is_postgres_running", lambda: runs)
    monkeypatch.setattr(db_init, "wait_until_accepting", lambda port, progress_cb: True)
    started = []
    monkeypatch.setattr(db_init, "start_postgres", lambda port: started.append(port) or len(started) < 2)
    port = new_node["ports"]["postgres"] = taken("127.0.0.1")
    db_init.full_init(new_node)
    assert started == [port if runs else port + 1]
    with pytest.raises(RuntimeError) as said:
        db_init.full_init(new_node)
    assert str(said.value) == "PostgreSQL did not start"


@pytest.mark.parametrize("made", [False, True], ids=["makes its cluster", "a node that stands"])
def test_a_start_moves_the_ports_only_of_a_node_it_makes(new_node, taken, monkeypatch, made):
    """The set-up closed before its database was made: the next start makes
    the node. A node that stands keeps its ports, and its refusal's words."""
    monkeypatch.setattr(db_init, "ensure_postgres", lambda *a, **k: None)
    monkeypatch.setattr(db_init, "get_pg_bin_dir", lambda: None)
    monkeypatch.setattr(db_init, "initialize_cluster", lambda *a, **k: None)
    monkeypatch.setattr(db_init, "cluster_made", lambda: made)
    started = []
    monkeypatch.setattr(db_init, "start_postgres", lambda port: started.append(port))
    port = new_node["ports"]["postgres"] = taken("127.0.0.1")
    said = ServiceManager(new_node)._start_postgres(None)
    assert started == [port if made else port + 1]
    assert said == (f"Port {port} is used by another program. Close it, or choose another port in Settings & Tools."
                    if made else "PostgreSQL did not start")
