"""The launcher's peer server is bounded against one peer
(desktop/p2p/sync_server.py, desktop/p2p/contact_log.py,
desktop/p2p/p2p_manager.py): the per-address window is checked before a
body is read or a signature checked, slice requests have a node-wide window,
a nested body is a refusal rather than an error, the contact log keeps what
its columns hold, and delivery has no unauthenticated trigger — a stored
reply wakes the friend's stream from the database's own notice, read on the
LISTEN loop's own connection; the key-rotation notice takes a nested body as
a refusal too."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from desktop.p2p import chat_client, contact_log, p2p_manager, sync_server
from desktop.p2p.sync_server import SyncServer


class _Log:
    def __init__(self):
        self.rows = []

    def record(self, **row):
        self.rows.append(row)


class _Pricer:
    def would_be(self, *a):
        return 0

    def mode(self):
        return "shadow"


async def _ok(request):
    await request.read()
    return web.json_response({"ok": True})


def _server():
    server = SyncServer("postgresql://unused")       # no account: the anonymous lane
    server._contact_log = _Log()
    server._price = lambda: _Pricer()
    return server


async def _requests(server, path, n, body=b"", method="POST"):
    app = web.Application(middlewares=[server._inbound_middleware])
    app.router.add_route(method, path, _ok)
    statuses = []
    async with TestServer(app) as ts:
        for _ in range(n):
            reader, writer = await asyncio.open_connection(ts.host, ts.port)
            writer.write(f"{method} {path} HTTP/1.1\r\nHost: peer\r\nContent-Type: application/json\r\n"
                         f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
            await writer.drain()
            reply = (await reader.read()).decode("latin-1")
            writer.close()
            statuses.append(int(reply.split(" ", 2)[1]))
    return statuses


def test_the_window_is_checked_before_the_body_or_the_signature():
    server = _server()
    authenticated = []
    real = server._authenticate_peer

    async def counting(request):
        authenticated.append(1)
        return await real(request)

    server._authenticate_peer = counting
    limit = sync_server.RATE_LIMIT_PER_MINUTE
    statuses = asyncio.run(_requests(server, "/api/sync/inventory", limit + 3, b'{"track_uuids": []}'))
    assert statuses[:limit] == [200] * limit and statuses[limit:] == [429] * 3
    assert len(authenticated) == limit                  # the refused ones cost no auth


def test_slice_requests_have_a_node_wide_window(monkeypatch):
    monkeypatch.setattr(sync_server, "SLICE_RATE_GLOBAL", 5)
    server = _server()
    server._slice_global["/api/lb/slice"] = []
    statuses = asyncio.run(_requests(server, "/api/lb/slice", 7, b'{"artist_mbids": []}'))
    assert statuses == [200] * 5 + [429] * 2


def test_a_nested_body_is_a_refusal_not_an_error():
    body = b"[" * 100_000 + b"]" * 100_000
    statuses = asyncio.run(_requests(_server(), "/api/sync/inventory", 1, body))
    assert statuses == [200]                             # the stub answers; no 500 on the way


def test_a_nested_rotation_notice_is_a_refusal_not_an_error():
    from aiohttp.test_utils import TestClient
    server = _server()
    server._chat_service = SimpleNamespace()
    body = b"[" * 100_000 + b"]" * 100_000

    async def post():
        app = web.Application()
        app.router.add_post("/api/chat/key-rotation", server.handle_chat_key_rotation)
        async with TestClient(TestServer(app)) as client:
            r = await client.post("/api/chat/key-rotation", data=body,
                                  headers={"Content-Type": "application/json"})
            return r.status

    assert asyncio.run(post()) == 400


def test_the_contact_log_keeps_what_its_columns_hold():
    log = contact_log.ContactLog(lambda: None)
    log.record(endpoint="sync.push", status=200, wall_ms=1.0, cpu_ms=1.0,
               bytes_in=10 ** 12, bytes_out=10 ** 12)
    row = log._queue[-1]
    assert row[7] == 2 ** 31 - 1 and row[8] == 2 ** 31 - 1
    assert contact_log.request_items(
        "/api/mb/slice", json.dumps({"names": ["Nul\u0000name"]}).encode()) == 1


def _quiet(server, monkeypatch):
    monkeypatch.setattr(server, "_price", lambda: SimpleNamespace(
        calibrate_w=lambda: None, w_ms=1.0))
    monkeypatch.setattr(server, "_admission", lambda: None)


def test_delivery_has_no_unauthenticated_trigger(monkeypatch):
    from desktop import node_identity
    from desktop.p2p import peer_auth
    from tests.p2p.test_witness_launcher import Node, _tls_context

    node = Node("launcher")
    monkeypatch.setattr(node_identity, "get_server_ssl_context", lambda: _tls_context(node))

    async def go():
        server = SyncServer("postgresql://unused", port=0)
        _quiet(server, monkeypatch)
        await server.start()
        try:
            port = server._site._server.sockets[0].getsockname()[1]
            reader, writer = await asyncio.open_connection(
                "127.0.0.1", port, ssl=peer_auth.pinned_ssl_context(node.pub))
            writer.write(b"POST /api/chat/trigger-send HTTP/1.1\r\nHost: peer\r\n"
                         b"Content-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
            reply = await reader.read()
            writer.close()
            return reply
        finally:
            await server.stop()

    reply = asyncio.run(go())
    assert b" 404 " in reply.split(b"\r\n", 1)[0]


def test_a_failed_tls_setup_opens_no_listener(monkeypatch):
    """No plain HTTP on the port UPnP maps when the TLS setup fails: the
    start raises before anything starts, and the caller's one error line says
    why (SECURITY-PRE-RELEASE §8 Q5, BACKLOG B-108)."""
    import socket

    from desktop import node_identity

    def broken():
        raise OSError("the identity folder cannot be written")

    monkeypatch.setattr(node_identity, "get_server_ssl_context", broken)
    with socket.socket() as held:          # bound, never listening: the port stays ours to ask
        held.bind(("127.0.0.1", 0))
        port = held.getsockname()[1]
        server = SyncServer("postgresql://unused", port=port)
        _quiet(server, monkeypatch)
        started = []
        monkeypatch.setattr(server._contact_log, "start", lambda: started.append("contact log"))
        with pytest.raises(sync_server.NoListener, match="TLS setup failed, so it opens no listener: "
                                                         "the identity folder cannot be written"):
            asyncio.run(server.start())
        assert server._site is None and server._runner is None and started == []
        with pytest.raises(ConnectionRefusedError):
            socket.create_connection(("127.0.0.1", port), timeout=2).close()
    asyncio.run(server.stop())


def test_p2p_goes_on_without_the_listener_its_tls_refused(monkeypatch, caplog):
    """At a health restart as at the start: one error line, no listener, and
    no restart asked by the health check after it — the rest of P2P goes on,
    naming the port nowhere: the router's mapping removed, the DHT's
    announces and the LAN beacon off, and a reachability verdict that comes
    later does not turn the announces back on. The stop before a restart
    leaves no stopped site behind (a stale one wedged every later
    restart)."""
    import logging
    import socket

    from desktop import node_identity
    from tests.p2p.test_witness_launcher import Node, _tls_context

    node = Node("launcher")
    tls = {"context": lambda: _tls_context(node)}
    monkeypatch.setattr(node_identity, "get_server_ssl_context", lambda: tls["context"]())
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    manager = p2p_manager.P2PManager.__new__(p2p_manager.P2PManager)
    manager._sync_server = SyncServer("postgresql://unused", port=port)
    manager._http_port = port
    manager._no_listener = False
    manager._health_fail_count = 0
    _quiet(manager._sync_server, monkeypatch)
    said = []
    manager._dht_service = SimpleNamespace(set_announces_enabled=lambda on: said.append(("announces", on)))
    manager._lan_discovery = SimpleNamespace(set_beaconing=lambda on: said.append(("beacon", on)))
    manager._upnp = SimpleNamespace(close_ports=lambda: said.append(("mapping", "removed")))

    async def relay_role(status):
        said.append(("relay role", status))

    manager._apply_relay_role = relay_role

    def broken():
        raise OSError("the identity folder cannot be written")

    async def go():
        assert await manager._open_listener() is True
        assert manager._sync_server._site is not None
        await manager._sync_server.stop()
        assert manager._sync_server._site is None and manager._sync_server._runner is None
        assert await manager._check_sync_server_health() == "no site"
        assert said == []
        tls["context"] = broken
        with caplog.at_level(logging.ERROR, logger=p2p_manager.__name__):
            assert await manager._open_listener() is False
        assert manager._sync_server._site is None
        assert await manager._check_sync_server_health() is None
        await manager._apply_reachability("reachable", "")
        await manager._sync_server.stop()

    asyncio.run(go())
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == [
        "the peer surface's TLS setup failed, so it opens no listener: the identity folder "
        "cannot be written — P2P goes on without it until the launcher's next start"]
    assert said == [("announces", False), ("beacon", False), ("mapping", "removed"),
                    ("announces", False), ("relay role", "reachable")]


def test_a_stored_reply_wakes_that_friends_stream():
    notes = [SimpleNamespace(channel="sautium_chat", payload="msg:7:out"),
             SimpleNamespace(channel="sautium_chat", payload="msg:8:in"),
             SimpleNamespace(channel="sautium_diag", payload="msg:9:out"),
             SimpleNamespace(channel="sautium_chat", payload="msg:x:out")]
    assert chat_client.replied_friends(notes) == {7}

    pinged = []
    manager = p2p_manager.P2PManager.__new__(p2p_manager.P2PManager)
    manager._sync_server = SimpleNamespace(has_wake_streams=lambda: True,
                                           ping_wake=lambda pk: pinged.append(pk))
    manager.db_dsn = "postgresql://unused"

    class _Conn:
        def cursor(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params):
            self.ids = params[0]

        def fetchall(self):
            return [("ab" * 32,)] if self.ids == [7] else []

    original = p2p_manager.psycopg2.connect
    p2p_manager.psycopg2.connect = lambda dsn: pytest.fail("a connection per notice")
    try:
        asyncio.run(manager._ping_wake_for(_Conn(), {7}))      # the LISTEN loop's own
    finally:
        p2p_manager.psycopg2.connect = original
    assert pinged == ["ab" * 32]


def test_notices_a_query_collected_are_handled_before_the_next_wait(monkeypatch):
    """A query on the LISTEN connection (the wake ping's) leaves the notices
    it read in conn.notifies, with nothing left on the socket to wake a wait."""
    from desktop.p2p import sync_walk
    handled, waits = [], []
    manager = p2p_manager.P2PManager.__new__(p2p_manager.P2PManager)
    manager._running = True
    manager._chat_client = None
    manager._sync_server = None
    manager._on_identity_rotated_cb = None
    manager.db_dsn = "postgresql://unused"

    class _Diag:
        def listening(self):
            handled.append("listening")

        def notes(self, channels):
            handled.append(set(channels))

    manager._diag = _Diag()

    class _Conn:
        notifies = [SimpleNamespace(channel="sautium_diag", payload="")]

        def set_isolation_level(self, level):
            pass

        def cursor(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql):
            pass

        def poll(self):
            pass

        def close(self):
            pass

    def readable(conn, timeout):
        waits.append(len(conn.notifies))
        manager._running = False
        return False

    monkeypatch.setattr(p2p_manager.psycopg2, "connect", lambda dsn: _Conn())
    monkeypatch.setattr(sync_walk, "readable", readable)
    asyncio.run(manager._listen_for_db_notifications())
    # the connect's look for decided support requests, then the notice
    # handled first, then the wait
    assert handled == ["listening", {"sautium_diag"}] and waits == [0]


def test_the_relay_off_notice_ends_the_slots_and_the_capability(monkeypatch):
    from desktop.p2p import sync_walk
    closed, withdrawn = [], []
    manager = p2p_manager.P2PManager.__new__(p2p_manager.P2PManager)
    manager._running, manager._chat_client, manager._on_identity_rotated_cb = True, None, None
    manager.db_dsn = "postgresql://unused"
    manager._sync_server = SimpleNamespace(close_relay_clients=lambda: closed.append(True))
    manager._dht_service = SimpleNamespace(withdraw_capability=withdrawn.append)
    manager._diag = SimpleNamespace(listening=lambda: None, notes=lambda channels: None)

    class _Conn:
        notifies = [SimpleNamespace(channel="sautium_relay_off", payload="")]

        def set_isolation_level(self, level):
            pass

        def cursor(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql):
            pass

        def poll(self):
            pass

        def close(self):
            pass

    def readable(conn, timeout):
        manager._running = False
        return False

    monkeypatch.setattr(p2p_manager.psycopg2, "connect", lambda dsn: _Conn())
    monkeypatch.setattr(sync_walk, "readable", readable)
    asyncio.run(manager._listen_for_db_notifications())
    assert closed == [True] and withdrawn == ["relay"]


def test_the_relay_cap_step_ends_the_slots_while_the_switch_is_off(monkeypatch):
    """The cap loop is the off notice's backstop: while relaying is off its
    every step ends the slots held, and no capability is looked up for it."""
    from desktop.p2p import dht_service
    closed, looked = [], []
    manager = p2p_manager.P2PManager.__new__(p2p_manager.P2PManager)
    manager._running = True
    manager._chat_client = SimpleNamespace(reachability="reachable")
    manager._sync_server = SimpleNamespace(close_relay_clients=lambda: closed.append(True))

    async def lookup(capability):
        looked.append(capability)
        manager._running = False
        return []

    def setting(key):
        manager._running = False
        return False if key == "p2p.relay_enabled" else None

    manager._dht_service = SimpleNamespace(lookup_capability=lookup)
    manager._read_setting = setting
    monkeypatch.setattr(dht_service, "REANNOUNCE_INTERVAL", 0)
    asyncio.run(asyncio.wait_for(manager._relay_cap_loop(), 5))
    assert closed == [True] and looked == []


def test_the_launcher_composes_the_one_diag_worker(monkeypatch, tmp_path):
    """P2PManager's side of the support worker (desktop/p2p/diag_worker.py):
    the node's key from its identity folder, a bundle over the launcher's
    sources — config.json, its backend on config.json's port, the data
    folder's logs — with its P2P status and verdict."""
    from desktop import config_manager, diag_bundle, node_identity
    from desktop.p2p import diag_worker
    collected = {}

    def collect(**kw):
        collected.update(kw)
        return b"tar"
    monkeypatch.setattr(diag_bundle, "collect", collect)
    monkeypatch.setattr(config_manager, "get_data_dir", lambda: tmp_path)
    monkeypatch.setattr(node_identity, "get_account_info", lambda: {"public_key_hex": "cd" * 32})
    monkeypatch.setattr(node_identity, "get_private_key_raw", lambda: b"\1" * 32)
    monkeypatch.setattr(node_identity, "sign_message", lambda message: b"sig")
    manager = p2p_manager.P2PManager("postgresql://unused", {"ports": {"web": 18123}})
    manager._chat_client = SimpleNamespace(reachability="cgnat")

    ident = manager._diag_identity()
    assert isinstance(ident, diag_worker.DiagIdentity) and ident.public_key_hex == "cd" * 32
    assert asyncio.run(manager._diag_collect({"id": "w"}, ["logs"], "cd" * 32)) == b"tar"
    sources = collected["sources"]
    assert sources.runtime == {"kind": "launcher"}
    assert sources.backend.routes is diag_bundle.BACKEND_READS
    assert sources.backend._client.base_url == "http://127.0.0.1:18123"
    assert sources.extra["reachability"] == "cgnat" and sources.extra["p2p_status"]["running"] is False
    assert (collected["granted"], collected["node_pubkey"]) == (["logs"], "cd" * 32)


def test_a_lost_mapping_is_no_longer_announced_and_the_verdict_is_asked_again():
    """The router refused a renewal: the mapper tells its listener None. The
    launcher's listener dropped it, so the DHT went on announcing the dead
    external port and nothing asked the verdict before its own hour (the
    Docker node's listener did both; PI-NODE-2C review round 1)."""
    manager = p2p_manager.P2PManager("postgresql://unused", {})
    announced, rechecks = [], []
    manager._http_port = 24680
    manager._dht_service = SimpleNamespace(set_announce_port=announced.append)
    manager._chat_client = SimpleNamespace(recheck_reachability=lambda: rechecks.append(1))
    manager._mapping_changed(31000)             # the router gave another external port
    manager._mapping_changed(None)              # ...and then refused its renewal
    assert announced == [31000, 24680] and len(rechecks) == 2
    manager._chat_client = None                 # the master runs no client half
    manager._mapping_changed(None)
    assert announced[-1] == 24680
