"""The launcher's PostgreSQL start (desktop/service_manager._start_postgres).

A database that cannot be set up stops the start with its reason: migration
001 needs pgvector on every node, and create_database creates it (B-509). A
server already running is first waited for until it takes connections, the
wait a start of its own has: `pg_ctl status` says running for a server that
crashed and is recovering, which answers every login "not yet" (57P03) —
never a reason a person is shown. The server here is a stand-in on
loopback that speaks the start of PostgreSQL's protocol. On Windows,
pgvector's own download comes before any of it (FIRST-RUN-1)."""

import socket
import struct
import sys
import threading
import types

import psycopg2
import pytest

from desktop import db_init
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
    monkeypatch.setattr(db_init, "is_postgres_running", lambda *a, **k: True)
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
    server = StandInServer(not_yet=1)
    set_up = []
    monkeypatch.setattr(db_init, "create_database",
                        lambda *a, **k: set_up.append(list(server.answers)))
    progress = []

    assert start(server, progress) is None
    assert set_up == [["57P03", "28P01"]]
    assert not any("starting up" in line for line in progress)


def test_a_database_that_cannot_be_set_up_stops_the_start(start, monkeypatch):
    def no_vector(*a, **k):
        raise psycopg2.errors.FeatureNotSupported('extension "vector" is not available')

    monkeypatch.setattr(db_init, "create_database", no_vector)
    monkeypatch.setattr(db_init, "run_migrations",
                        lambda *a, **k: pytest.fail("migrations ran past the failed setup"))

    assert start(StandInServer(not_yet=0), []) == (
        'The database could not be set up: extension "vector" is not available')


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
    monkeypatch.setattr(ServiceManager, "_kill_orphan_on_port", staticmethod(swept.append))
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
    assert said.endswith("check the internet connection, then start Sautium again.")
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
