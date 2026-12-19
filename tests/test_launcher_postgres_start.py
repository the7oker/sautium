"""The launcher's PostgreSQL start (desktop/service_manager._start_postgres).

A database that cannot be set up stops the start with its reason: migration
001 needs pgvector on every node, and create_database creates it (B-509). A
server already running is first waited for until it takes connections, the
wait a start of its own has: `pg_ctl status` says running for a server that
crashed and is recovering, which answers every login "not yet" (57P03) —
never a reason a person is shown. The server here is a stand-in on
loopback that speaks the start of PostgreSQL's protocol."""

import socket
import struct
import threading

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
    monkeypatch.setattr(db_init, "download_portable_postgres", lambda *a, **k: True)
    monkeypatch.setattr(db_init, "get_pg_bin_dir", lambda *a, **k: tmp_path)
    monkeypatch.setattr(db_init, "initialize_cluster", lambda *a, **k: None)
    monkeypatch.setattr(db_init, "is_postgres_running", lambda *a, **k: True)
    monkeypatch.setattr(db_init, "run_migrations", lambda *a, **k: 0)
    monkeypatch.setattr(ServiceManager, "_wait_for_postgres", lambda self, password, port: True)
    servers = []

    def run(server: StandInServer, progress: list):
        servers.append(server)
        sm = ServiceManager({"ports": {"web": 18999, "postgres": server.port}})
        return sm._start_postgres(progress.append)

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
