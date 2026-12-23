"""The launcher's PostgreSQL start (desktop/service_manager._start_postgres).

A database that cannot be set up stops the start with its reason: migration
001 needs pgvector on every node, and create_database creates it (B-509). A
server is waited for until it takes connections, whoever started it: one that
crashed and is recovering runs, and answers every login "not yet" (57P03) —
never a reason a person is shown. Whether it is ours that runs is one rule
(db_init._running_postmaster), asked at every place that asks. The server here is a stand-in on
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

from desktop import db_init, node_backup
from desktop.service_manager import ServiceManager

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
    monkeypatch.setattr(db_init, "_running_postmaster", lambda data_dir: Postmaster())
    monkeypatch.setattr(db_init, "await_closing", lambda progress_cb=None: None)
    monkeypatch.setattr(db_init, "settle_password", lambda config, port: None)
    monkeypatch.setattr(db_init, "settle_engine", lambda *a, **k: None)
    monkeypatch.setattr(db_init, "run_migrations", lambda *a, **k: 0)
    monkeypatch.setattr(ServiceManager, "_wait_for_postgres", lambda self, password, port: True)
    servers = []

    def run(server: StandInServer, progress: list):
        servers.append(server)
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
    monkeypatch.setattr(db_init, "is_postgres_running", lambda *a, **k: True)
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
