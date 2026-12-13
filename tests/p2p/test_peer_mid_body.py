"""B-23: a client that leaves mid-body — anyone who can reach a peer port can,
unsigned — is a line at debug and an answer nobody reads: never a 500 and
never a traceback. On the wire, each peer surface served over TLS as a node
serves it — the Docker node's (`p2p_app.app` on the peer protocol) and the
launcher's (SyncServer's middleware on aiohttp) — for a body the identity
gate reads whole (an identity-bound path) and one a route reads itself (a
chat route). The client leaves once the server is ready for the body: it
asks for `100 Continue`, which uvicorn sends at the app's first read of it
and aiohttp before its handler runs."""

import logging
import queue
import socket
import ssl
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
for p in (REPO, REPO / "backend"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

pytest.importorskip("uvicorn")
from aiohttp import web  # noqa: E402

from desktop.p2p.sync_server import SyncServer  # noqa: E402
from tests.p2p.pinned_peer import DockerSurface, Node, Served, tls_context  # noqa: E402

NODE = Node("server")
PATHS = ("/api/sync/pull", "/api/chat/handshake")       # the gate's read, a route's own


def _leave_mid_body(port: int, path: str) -> None:
    """Half of a 100-byte body once the server reads it, then the
    connection closed."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    with socket.create_connection(("127.0.0.1", port), timeout=10) as raw, \
            ctx.wrap_socket(raw) as tls:
        tls.sendall(f"POST {path} HTTP/1.1\r\nHost: peer\r\nContent-Type: application/json\r\n"
                    "Content-Length: 100\r\nExpect: 100-continue\r\n\r\n".encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = tls.recv(4096)
            assert chunk, f"{path}: the server closed before reading the body"
            head += chunk
        assert head.startswith(b"HTTP/1.1 100"), head
        tls.sendall(b'{"items": [')


@pytest.fixture
def lines(caplog, monkeypatch):
    """Every record at debug and above, uvicorn's own included: DockerSurface
    gives uvicorn no logging config of its own, and one an earlier server in
    this process gave (`uvicorn` propagating nothing) is undone here."""
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(logging.getLogger("uvicorn"), "propagate", True)
    return caplog


def _quiet_but_said(lines, path: str) -> None:
    loud = [(r.name, r.levelname, r.getMessage()) for r in lines.records
            if r.levelno >= logging.ERROR or r.exc_info]
    assert loud == [], loud
    assert any(r.levelno == logging.DEBUG and f"POST {path} from 127.0.0.1: the client left mid-body"
               in r.getMessage() for r in lines.records), path


@pytest.mark.parametrize("path", PATHS)
def test_the_docker_peer_surface_answers_a_client_that_left_mid_body_at_debug(path, lines, monkeypatch):
    import p2p_app
    recorded = queue.Queue()
    monkeypatch.setattr(p2p_app, "_log", SimpleNamespace(record=lambda **row: recorded.put(row),
                                                         start=lambda: None, stop=lambda: None))
    surface = DockerSurface(tls_context(NODE))
    try:
        _leave_mid_body(surface.port, path)
        row = recorded.get(timeout=10)
    finally:
        surface.close()
    assert row["status"] == 400
    _quiet_but_said(lines, path)


@pytest.mark.parametrize("path", PATHS)
def test_the_launchers_peer_surface_answers_a_client_that_left_mid_body_at_debug(path, lines):
    srv = SyncServer("unused", port=0, node_id=NODE.pub, account_info={
        "public_key_hex": NODE.pub, "username": NODE.name, "invite_code": NODE.invite})
    recorded = queue.Queue()
    srv._contact_log = SimpleNamespace(record=lambda **row: recorded.put(row))

    async def reads_its_body(request):
        return web.json_response(await request.json())
    app = web.Application(middlewares=[srv._inbound_middleware])
    for p in PATHS:
        app.router.add_post(p, reads_its_body)
    served = Served(app, tls_context(NODE))
    try:
        _leave_mid_body(served.port, path)
        row = recorded.get(timeout=10)
    finally:
        served.close()
    assert row["status"] == 400
    _quiet_but_said(lines, path)
