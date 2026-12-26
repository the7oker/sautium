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

from desktop.p2p import chat_client, contact_log, dht_service, p2p_manager, sync_server
from desktop.p2p.sync_server import SyncServer



class _Untold:
    """The launcher's record of its loops' stops (backend_serve.LoopsStopped,
    B-390) for a manager that tells no backend: what its loops stopped with."""

    def __init__(self):
        self.said = []

    def stopped(self, name, channels, e):
        self.said.append((name, list(channels), type(e).__name__))

    def tell(self):
        pass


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


def test_a_body_that_does_not_come_ends_its_request_and_connection(monkeypatch):
    """aiohttp's own deadline is for a request's head alone."""
    monkeypatch.setattr(sync_server.wire, "BODY_DEADLINE_S", 0.3)
    server, handled = _server(), []

    async def scene():
        async def handler(request):
            handled.append(1)
            return web.json_response({})
        app = web.Application(middlewares=[server._inbound_middleware])
        app.router.add_post("/api/sync/inventory", handler)
        ts = TestServer(app)
        # What aiohttp still waits for a late body's rest before it closes (10 s)
        await ts.start_server(lingering_time=0.2)
        try:
            reader, writer = await asyncio.open_connection(ts.host, ts.port)
            writer.write(b"POST /api/sync/inventory HTTP/1.1\r\nHost: peer\r\nContent-Type: application/json\r\n"
                         b"Content-Length: 100\r\n\r\n{")
            await writer.drain()
            reply = await asyncio.wait_for(reader.read(), 10)       # to its end: the server closed it
            writer.close()
            return reply
        finally:
            await ts.close()
    reply = asyncio.run(scene())
    assert reply.startswith(b"HTTP/1.1 408 ") and not handled


def _serving():
    """A surface whose owner shares, and which carries."""
    server = _server()
    server._serving_enabled, server._carry_budget = lambda: True, lambda: 10
    return server


@pytest.mark.parametrize("body", [b"[1]", b"5", b"null", b'{"a": "\\u0000"}', b'{"a": "\\ud800"}', b"\xff"])
def test_every_route_answers_a_body_that_is_no_object_of_text_as_malformed(body):
    from aiohttp.test_utils import TestClient
    server = _serving()
    server._chat_service = SimpleNamespace(friend_for_key=lambda key: None)
    app = server.build_app()
    asked = []

    async def scene():
        async with TestClient(TestServer(app)) as client:
            for route in list(app.router.routes()):
                if route.method != "POST":
                    continue
                path = route.resource.canonical.replace("{category}", "segments")
                r = await client.post(path, data=body, headers={"Content-Type": "application/json"})
                asked.append((path, r.status))
    asyncio.run(scene())
    # 401, 403, 503: a route that has no one to answer before it reads
    assert len(asked) > 10 and [a for a in asked if a[1] not in (400, 401, 403, 404, 413, 422, 503)] == []


@pytest.mark.parametrize("path, key", [("/api/sync/inventory", "track_uuids"), ("/api/sync/pull/segments", "uuids"),
                                       ("/api/sync/offer", "recordings")])
@pytest.mark.parametrize("asked", ["x", ["x"], [5], ["{00000000-0000-0000-0000-000000000001}"], [[]],
                                   ["00000000-0000-0000-0000-000000000001"] * 10_001])
def test_what_a_request_asks_about_is_uuids(path, key, asked):
    from aiohttp.test_utils import TestClient

    async def post():
        async with TestClient(TestServer(_serving().build_app())) as client:
            return (await client.post(path, json={key: asked})).status
    assert asyncio.run(post()) == 400


def test_a_body_declared_over_the_surfaces_bound_is_refused_unread():
    async def scene():
        ts = TestServer(_server().build_app())
        await ts.start_server(lingering_time=0.2)
        try:
            reader, writer = await asyncio.open_connection(ts.host, ts.port)
            writer.write(b"POST /api/sync/inventory HTTP/1.1\r\nHost: peer\r\nContent-Type: application/json\r\n"
                         b"Content-Length: 1000000000000\r\n\r\n{")
            await writer.drain()
            reply = await asyncio.wait_for(reader.read(), 10)
            writer.close()
            return reply
        finally:
            await ts.close()
    assert asyncio.run(scene()).startswith(b"HTTP/1.1 413 ")


def test_a_pushed_item_the_database_does_not_keep_is_left_to_the_importer(monkeypatch):
    from aiohttp.test_utils import TestClient
    from desktop import sync_client
    server, given = _serving(), []
    monkeypatch.setattr(sync_client, "import_pushed",
                        lambda dsn, category, payload, budget, **_kw: given.append(payload["items"]) or 0)

    async def post(raw):
        async with TestClient(TestServer(server.build_app())) as client:
            return (await client.post("/api/sync/push/segments", data=raw,
                                      headers={"Content-Type": "application/json"})).status
    assert asyncio.run(post(b'{"items": [{"a": "\\u0000"}, {"a": "b"}]}')) == 200
    assert given == [[{"a": "\x00"}, {"a": "b"}]]
    for raw in (b"{", b"[1]", b'{"items": 5}', b"[" * 100_000):
        assert asyncio.run(post(raw)) == 400
    assert len(given) == 1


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
    from tests.p2p.pinned_peer import Node, tls_context

    node = Node("launcher")
    monkeypatch.setattr(node_identity, "get_server_ssl_context", lambda: tls_context(node))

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


def test_the_peer_surface_starts_beside_a_backup(monkeypatch, scratch_dsn):
    """pg_dump holds a read lock on every table to its end, and a weekly
    backup may wait an evening for the music (B-645). Until 2026-12-26 each
    start altered two tables of the peer surface, whose columns the migrations
    make, and stood behind it."""
    import psycopg2

    from desktop import node_identity
    from desktop.p2p.identity_registry import psycopg2_conn_factory
    from tests.p2p.pinned_peer import Node, tls_context

    monkeypatch.setattr(node_identity, "get_server_ssl_context", lambda: tls_context(Node("launcher")))
    dump = psycopg2.connect(scratch_dsn)
    with dump.cursor() as cur:
        cur.execute("""SELECT string_agg(format('%I', relname), ', ') FROM pg_class
                        WHERE relkind = 'r' AND relnamespace = 'public'::regnamespace""")
        cur.execute(f"LOCK TABLE {cur.fetchone()[0]} IN ACCESS SHARE MODE")

    async def go():
        server = SyncServer(scratch_dsn, port=0)
        _quiet(server, monkeypatch)
        try:
            await asyncio.wait_for(server.start(), 10)
            server._contact_log.record(endpoint="sync.pull", status=200, wall_ms=1.0, cpu_ms=1.0, gate_price=3,
                                       gate_status="ok")
        finally:
            dump.close()            # what waits behind it goes on, or the test's thread never ends
            await server.stop()
    asyncio.run(go())
    with psycopg2_conn_factory(scratch_dsn) as conn, conn.cursor() as cur:
        cur.execute("SELECT endpoint, gate_price, gate_status FROM p2p_contact_events")
        assert cur.fetchall() == [("sync.pull", 3, "ok")]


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


@pytest.fixture
def igd(monkeypatch):
    """A router that maps whatever it is asked (its table the test reads)."""
    from desktop.p2p import upnp_service

    router = SimpleNamespace(lanaddr="192.168.7.20", table={},
                             externalipaddress=lambda: "127.0.0.1")
    router.getspecificportmapping = lambda ext, proto: router.table.get((ext, proto))
    router.addportmapping = lambda ext, proto, host, port, *_: router.table.update(
        {(ext, proto): (host, port)}) or True
    router.deleteportmapping = lambda ext, proto: router.table.pop((ext, proto), None) is not None
    monkeypatch.setattr(upnp_service, "HAS_UPNP", True)
    monkeypatch.setattr(upnp_service, "discover_igd", lambda: router)
    return router


def test_p2p_goes_on_without_the_listener_its_tls_refused(monkeypatch, caplog, igd):
    """At a health restart as at the start: one error line, no listener, and
    no restart asked by the health check after it — the rest of P2P goes on,
    naming the port nowhere: the router's mapping removed, its renewal ended
    and no mapping made again (the manager's own gate), the LAN beacon off
    whatever the sharing switch says, and the verdict "unreachable" at once
    and at every probe after — the DHT's own announces, the relay role and
    the directory's listing (node_hints.Volunteer: the verdict and the
    listener both its gates) follow it. The stop before a restart
    leaves no stopped site behind (a stale one wedged every later
    restart)."""
    import logging

    from desktop import node_identity
    from desktop.p2p import node_hints
    from desktop.p2p.upnp_service import UPnPService
    from tests.p2p.pinned_peer import Node, tls_context

    node = Node("launcher")
    tls = {"context": lambda: tls_context(node)}
    monkeypatch.setattr(node_identity, "get_server_ssl_context", lambda: tls["context"]())
    mapped = 24680                       # the router's word; the listener binds a port of its own
    manager = p2p_manager.P2PManager.__new__(p2p_manager.P2PManager)
    manager.config = {}
    manager._running = True
    manager._sync_server = SyncServer("postgresql://unused", port=0)
    manager._http_port = mapped
    manager._no_listener = False
    manager._health_fail_count = 0
    manager._sharing_read = True
    manager._read_setting = lambda key: None
    _quiet(manager._sync_server, monkeypatch)
    monkeypatch.setattr(manager._sync_server, "sharing_changed", lambda: (True, True))
    said = []

    async def hold_offer(offer):
        said.append(("held", sorted(offer)))
    manager._dht_service = SimpleNamespace(
        set_verdict=lambda status, port: said.append(("announces", status)), hold_offer=hold_offer,
        network_answers=lambda: None)
    manager._lan_discovery = SimpleNamespace(set_beaconing=lambda on: said.append(("beacon", on)))
    manager._upnp = UPnPService(ports=[mapped], gate=manager._holds_peer_port)
    client = chat_client.ChatClient(None, identity=lambda: None, announce_port=lambda: mapped,
                                    heuristic=manager._local_tells,
                                    on_reachability=manager._apply_reachability)
    manager._chat_client = client

    async def written(values, notify=None):
        said.append(("verdict", values["p2p.reachability"]))

    monkeypatch.setattr(client, "_write_settings", written)
    registered = []
    monkeypatch.setattr(node_identity, "get_account_info", lambda: {"public_key_hex": node.pub})
    monkeypatch.setattr(p2p_manager.master_node, "_role", False)
    monkeypatch.setattr(node_hints, "register", lambda pub, sign, port, caps: registered.append(port))
    monkeypatch.setattr(manager._sync_server, "mb_dump_version", lambda: None)
    monkeypatch.setattr(manager._sync_server, "lb_dump_version", lambda: None)
    monkeypatch.setattr(manager._sync_server, "_serving_enabled", lambda: True)
    manager._volunteer = manager._build_volunteer()

    def broken():
        raise OSError("the identity folder cannot be written")

    async def directory_pass():
        manager._volunteer._listed = None          # the hour: what was listed is due again
        await manager._volunteer.step()

    async def go():
        manager._sharing_lock, manager._offer_lock = asyncio.Lock(), asyncio.Lock()
        client.running, client.reachability, client.verdict_port = True, "reachable", mapped
        assert await manager._open_listener() is True
        assert manager._sync_server._site is not None
        assert manager._upnp.open_ports() == "127.0.0.1" and (mapped, "TCP") in igd.table
        manager._upnp_renewal_task = asyncio.create_task(
            manager._upnp.keep_mapped(mapped, lambda ext: None))
        await directory_pass()
        assert registered == [mapped]
        await manager._sync_server.stop()
        assert manager._sync_server._site is None and manager._sync_server._runner is None
        assert await manager._check_sync_server_health() == "no site"
        assert said == []

        tls["context"] = broken
        with caplog.at_level(logging.ERROR, logger=p2p_manager.__name__):
            assert await manager._open_listener() is False
        assert manager._sync_server._site is None
        assert await manager._check_sync_server_health() is None
        with pytest.raises(asyncio.CancelledError):
            await manager._upnp_renewal_task
        assert igd.table == {}
        assert manager._upnp.renew_ports() is False and manager._upnp.open_ports() is None
        assert igd.table == {}
        assert client.reachability == "unreachable"
        assert client._heuristic() == ("unreachable", "the peer surface has no listener")
        await manager._sharing_changed()
        await directory_pass()
        assert registered == [mapped]

    asyncio.run(go())
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == [
        "the peer surface's TLS setup failed, so it opens no listener: the identity folder "
        "cannot be written — P2P goes on without it until the launcher's next start"]
    offered = ("held", ["lbslices", "mbslices", "sync"])      # relay too, were it reachable
    assert said == [("beacon", False), ("announces", "unreachable"), offered,
                    ("verdict", "unreachable"), ("beacon", False), offered]


def test_the_launcher_lists_itself_as_before_and_at_its_verdict(monkeypatch):
    """The launcher's side of the directory (P2PManager._build_volunteer, on
    the rule node_hints.Volunteer holds for both runtimes) lists what it
    listed before: sync; its dump, else its slices unless its config serves
    none; relay unless the switch is off — at the port peers dial, the
    router's external one when mapped. Nothing while it has no account, while
    it is the master, or while its verdict is short of reachable; a verdict
    turned reachable lists it at once (until 2026-12-14 the first look came
    at the start, before any verdict, and the next an hour later). Since
    2026-12-14 (DOCKER-HINTS-1) what it passes on follows the sharing
    switches: with them off, relay alone, or nothing listed."""
    from desktop import node_identity
    from desktop.backend_serve import LoopsStopped
    from desktop.p2p import node_hints
    from tests.p2p.pinned_peer import Node
    from tests.p2p.test_node_hints import _looks

    node = Node("launcher")
    manager = p2p_manager.P2PManager("dbname=unused", {"mb_slice": {"serve": False}},
                                     LoopsStopped(lambda: manager.db_dsn))
    manager._http_port, manager._no_listener = 19000, False
    manager._upnp = SimpleNamespace(get_external_port=lambda port: 24680 if port == 19000 else None)
    serving = [True]
    manager._dht_service = dht_service.DHTService(sharing_enabled=lambda: True)     # never started

    async def no_role():                                 # the relay role: test_p2p_offer
        return None
    manager._apply_relay_role = no_role
    manager._sync_server = SimpleNamespace(mb_dump_version=lambda: None,
                                           lb_dump_version=lambda: "2026-12-01",
                                           _serving_enabled=lambda: serving[0])
    switches = {}
    manager._read_setting = switches.get
    manager._chat_client = chat_client.ChatClient(SimpleNamespace(), identity=lambda: None,
                                                  announce_port=manager._announce_port)
    account = {"public_key_hex": node.pub}
    monkeypatch.setattr(node_identity, "get_account_info", lambda: dict(account) if account else None)
    monkeypatch.setattr(node_identity, "sign_message", node.key.sign)
    monkeypatch.setattr(p2p_manager.master_node, "_role", False)
    sent = []
    monkeypatch.setattr(node_hints, "register",
                        lambda pub, sign, port, caps: sent.append((pub, port, caps)))

    async def go():
        manager._volunteer = manager._build_volunteer()
        look = _looks(manager._volunteer)
        task = asyncio.create_task(manager._volunteer.run())
        assert await look() is False and sent == []                 # the start: no verdict yet
        manager._chat_client.reachability, manager._chat_client.verdict_port = "reachable", 24680
        await manager._apply_reachability("reachable", "master probe connected", 24680)
        assert await look() is True
        assert sent == [(node.pub, 24680, ["lbdump", "relay", "sync"])]
        task.cancel()
        # the launcher's own settings, one by one
        volunteer = manager._build_volunteer()
        serving[0] = False                                      # sharing, or passing on, off
        assert await volunteer.step() is True and sent[-1][2] == ["relay"]
        switches["p2p.relay_enabled"] = False
        assert await volunteer.step() is False and len(sent) == 2       # nothing to offer
        serving[0] = True
        manager.config = {}
        manager._sync_server.lb_dump_version = lambda: None
        assert await volunteer.step() is True
        assert sent[-1][2] == ["lbslices", "mbslices", "sync"]
        unlisted = {
            "no account": (lambda: account.clear(), lambda: account.update(public_key_hex=node.pub)),
            "the master": (lambda: setattr(p2p_manager.master_node, "_role", True),
                           lambda: setattr(p2p_manager.master_node, "_role", False)),
            "unreachable": (lambda: setattr(manager._chat_client, "reachability", "cgnat"),
                            lambda: setattr(manager._chat_client, "reachability", "reachable")),
            "no listener": (lambda: setattr(manager, "_no_listener", True),
                            lambda: setattr(manager, "_no_listener", False)),
        }
        for why, (fail, restore) in unlisted.items():
            fail()
            assert await manager._build_volunteer().step() is False, why
            restore()
        assert len(sent) == 3
        assert await manager._build_volunteer().step() is True     # every gate open again
    asyncio.run(go())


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


class _ListenConn:
    """A LISTEN connection holding the notices `notes`, collected by a query
    before: nothing more comes on its socket."""

    def __init__(self, *notes):
        self.notifies = list(notes)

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
    manager._cert_state = None                  # born: no waiter for the certificate
    manager.db_dsn = "postgresql://unused"
    manager._loops_stopped = _Untold()

    class _Diag:
        def listening(self):
            handled.append("listening")

        def notes(self, channels):
            handled.append(set(channels))

    manager._diag = _Diag()

    async def wait_readable(conn):
        waits.append(len(conn.notifies))
        raise asyncio.CancelledError            # the stop: its cancel ends the wait

    monkeypatch.setattr(p2p_manager.psycopg2, "connect",
                        lambda dsn, **kw: _ListenConn(SimpleNamespace(channel="sautium_diag", payload="")))
    monkeypatch.setattr(sync_walk, "wait_readable", wait_readable)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(manager._listen_for_db_notifications())
    # the connect's look for decided support requests, then the notice
    # handled first, then the wait
    assert handled == ["listening", {"sautium_diag"}] and waits == [0]


@pytest.mark.parametrize("channel", ["sautium_relay_off", "sautium_relay_on"])
def test_the_relay_notices_end_the_slots_and_the_capability_and_wake_the_listing(monkeypatch, channel):
    """Off: the slots held end and the DHT's capability goes. On: a node
    reachable at the port it names holds it again at once (P2P-OFFER-1;
    before, at its next verdict or cap step). Either way the directory's
    listing looks again (its relay capability follows the switch)."""
    from desktop.p2p import sync_walk
    off = channel == "sautium_relay_off"
    closed, held, woken = [], [], []
    manager = p2p_manager.P2PManager.__new__(p2p_manager.P2PManager)
    manager.config = {}
    manager._volunteer = SimpleNamespace(wake=lambda: woken.append(True))
    manager._running, manager._on_identity_rotated_cb = True, None
    manager._chat_client = SimpleNamespace(reachable_at=lambda port: port == 24680)
    manager._http_port, manager._upnp = 24680, None
    manager._cert_state = None
    manager.db_dsn = "postgresql://unused"
    manager._loops_stopped = _Untold()
    manager._read_setting = lambda key: not off if key == "p2p.relay_enabled" else None
    manager._sync_server = SimpleNamespace(
        close_relay_clients=lambda: closed.append(True), relay_has_room=lambda: True,
        _relay_clients={}, _serving_enabled=lambda: True, mb_dump_version=lambda: None,
        lb_dump_version=lambda: None, set_client_announce_cbs=lambda announce, withdraw: None,
        admissions=SimpleNamespace(announced=None))

    async def hold_offer(offer):
        held.append(sorted(offer))
        manager._held.set()
    manager._dht_service = SimpleNamespace(hold_offer=hold_offer, withdraw_client=None,
                                           set_client_announcers_listener=lambda cb: None)
    manager._diag = SimpleNamespace(listening=lambda: None, notes=lambda channels: None)

    async def wait_readable(conn):
        await manager._held.wait()              # the role's turn, then the stop
        raise asyncio.CancelledError            # the stop: its cancel ends the wait

    async def scene():
        manager._offer_lock, manager._held = asyncio.Lock(), asyncio.Event()
        await manager._listen_for_db_notifications()

    monkeypatch.setattr(p2p_manager.psycopg2, "connect",
                        lambda dsn, **kw: _ListenConn(SimpleNamespace(channel=channel, payload="")))
    monkeypatch.setattr(sync_walk, "wait_readable", wait_readable)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(asyncio.wait_for(scene(), 20))
    slices = ["lbslices", "mbslices", "sync"]
    assert closed == ([True] if off else []) and woken == [True]
    assert held == [slices if off else sorted(slices + ["relay"])]


def test_a_bug_in_the_listen_loop_ends_it(monkeypatch):
    """B-376: a bare manager with no certificate state — the loop's read of
    it raised AttributeError, said at debug and retried every 5 s, and a
    test file hung 45 minutes. The bug ends the loop, raised to the task's
    owner, who says it (_said_if_failed), and reported."""
    manager = p2p_manager.P2PManager.__new__(p2p_manager.P2PManager)
    manager._running, manager._diag = True, None
    manager.db_dsn = "postgresql://unused"
    manager._loops_stopped = _Untold()
    reported = []
    manager._diag_record = lambda kind, detail: reported.append((kind, detail["error"]))
    monkeypatch.setattr(p2p_manager.psycopg2, "connect", lambda dsn, **kw: _ListenConn())
    with pytest.raises(AttributeError, match="_cert_state"):
        asyncio.run(asyncio.wait_for(manager._listen_for_db_notifications(), 10))
    assert reported == [("listen.stopped", "AttributeError")]       # for support, as it ends
    # and for the owner: the launcher tells its backend, by the loop's name (B-390)
    [(name, channels, error)] = manager._loops_stopped.said
    assert (name, error) == ("launcher-p2p-listen", "AttributeError") and "sautium_chat" in channels


def test_the_relay_cap_step_ends_the_slots_while_the_switch_is_off(monkeypatch):
    """The cap loop is the off notice's backstop: while relaying is off its
    every step ends the slots held, and no capability is looked up for it —
    and it holds what the node offers, the events' safety net (a read the
    database did not answer at the switch's move is held here; P2P-OFFER-1's
    review F3)."""
    closed, looked, held = [], [], []
    manager = p2p_manager.P2PManager.__new__(p2p_manager.P2PManager)
    manager._running = True
    manager._chat_client = SimpleNamespace(reachable_at=lambda port: True)
    manager._sync_server = SimpleNamespace(close_relay_clients=lambda: closed.append(True))

    async def hold_offer():
        held.append(True)
    manager._hold_offer = hold_offer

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
    assert closed == [True] and looked == [] and held == [True]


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
    manager = p2p_manager.P2PManager("postgresql://unused", {"ports": {"web": 18123}}, _Untold())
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
    manager = p2p_manager.P2PManager("postgresql://unused", {}, _Untold())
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
