"""A relay slot only for a node that needs one, and one key on a bounded
number of relays (RELAY-ADMIT-1, B-164; desktop/p2p/relay_admit.py) — both
relay surfaces (the launcher's sync server and the Docker node's route), the
client half both runtimes run, and the DHT's hand-over of the replies.

Everything runs on loopback, which the vantage rule is told to take for the
internet (as the probe's own tests do); every node that answers — the client
a relay knocks on, the relays a count verifies, the relay a client dials — is
a real aiohttp app over TLS bound to its key. The DHT is the one thing faked:
its replies are handed to the relay as libtorrent's would be (measured,
RELAY-ADMIT-1-PROPOSAL §11.1)."""

import asyncio
import json
import socket
import ssl
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("psycopg2")
from aiohttp import web  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
for p in (REPO, REPO / "backend"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from desktop.p2p import addrs, chat_client as cc, relay_admit  # noqa: E402
from desktop.p2p.chat_wire import voucher_payload  # noqa: E402
from desktop.p2p.sync_server import SyncServer  # noqa: E402
from desktop.p2p.wake_registry import WakeRegistry  # noqa: E402
from tests.p2p.pinned_peer import Node, tls_context  # noqa: E402

HOST, CLIENT = Node("host"), Node("client")


@pytest.fixture(autouse=True)
def loopback_is_the_internet(monkeypatch):
    monkeypatch.setattr(addrs, "is_internet_vantage", lambda host: True)


def _free_port() -> int:
    """A port nothing listens on: a dead relay, a client that answers no knock."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Surface:
    """An aiohttp app over TLS bound to `node`'s key, on the test's own loop;
    `hits` counts the requests it read."""

    def __init__(self, node: Node, routes, host: str = "127.0.0.1"):
        self.node, self.host, self.hits = node, host, 0
        self.app = web.Application()
        for method, path, handler in routes:
            self.app.router.add_route(method, path, self._counted(handler))

    def _counted(self, handler):
        async def counted(request):
            self.hits += 1
            return await handler(request)
        return counted

    async def __aenter__(self):
        self.runner = web.AppRunner(self.app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, self.host, 0, ssl_context=tls_context(self.node))
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        await self.runner.cleanup()


def _health(says: str):
    async def health(_request):
        return web.json_response({"node_id": says, "type": "sautium-peer"})
    return health


def _client_surface(says: str = None, on_request=None) -> Surface:
    """The client's peer surface, answering a knock as itself (or as `says`);
    `on_request(request)` hears each request it reads."""
    async def health(request):
        if on_request:
            on_request(request)
        return web.json_response({"node_id": says or CLIENT.pub, "type": "sautium-peer"})
    return Surface(CLIENT, [("GET", "/health", health)])


def _voucher(relay_pub: str, *, client=CLIENT, until: int = None, signed_for: str = None) -> dict:
    until = until or int(time.time()) + 3600
    return {"client_pubkey": client.pub, "invite_code": client.invite, "relay_pubkey": relay_pub,
            "until": until, "signature": client.key.sign(
                voucher_payload(client.pub, signed_for or relay_pub, until).encode()).hex()}


def _relay(node: Node, voucher=..., *, says: str = None, host: str = "127.0.0.1") -> Surface:
    """A relay carrying CLIENT: its /health, and its voucher as senders ask
    for it (None: it carries no such client — released)."""
    if voucher is ...:
        voucher = _voucher(node.pub)

    async def answer(request):
        asked = request.query.get("pubkey") or request.query.get("invite")
        if voucher is None or asked not in (voucher["client_pubkey"], voucher["invite_code"]):
            return web.json_response({"error": "no such client"}, status=404)
        return web.json_response(voucher)
    return Surface(node, [("GET", "/health", _health(says or node.pub)),
                          ("GET", "/api/relay/voucher", answer)], host=host)


# ---------------------------------------------------------------------------
# The shared module
# ---------------------------------------------------------------------------

def test_a_port_is_taken_as_the_probe_takes_one():
    assert [relay_admit.valid_port(v) for v in ("8801", 8801, "1", "65535")] == [8801, 8801, 1, 65535]
    assert [relay_admit.valid_port(v) for v in ("", None, "0", "65536", "-1", "abc", "8801.5",
                                                [], {})] == [None] * 9


def test_only_a_relay_that_proves_the_clients_voucher_counts():
    async def scene():
        good, released, wrong_relay, forged, expired, other = (Node(n) for n in (
            "good", "released", "wrong", "forged", "expired", "other"))
        dead = _free_port()
        async with _relay(good) as a, _relay(released, None) as b, \
                _relay(wrong_relay, _voucher(other.pub)) as c, \
                _relay(forged, _voucher(forged.pub, signed_for=other.pub)) as d, \
                _relay(expired, _voucher(expired.pub, until=int(time.time()) - 5)) as e, \
                _relay(CLIENT, says=CLIENT.pub) as itself, \
                _relay(other, says=good.pub) as liar:
            ends = [("127.0.0.1", s.port) for s in (a, b, c, d, e, itself, liar)] + [("127.0.0.1", dead)]
            proven = await relay_admit.proven_relays(ends, CLIENT.pub)
            again = await relay_admit.proven_relays(ends, CLIENT.pub,
                                                    skip=frozenset({good.pub}))
        return proven, again, a.port, good
    proven, again, port, good = asyncio.run(scene())
    # released (404), a voucher for another relay, one signed for another, an
    # expired one, the client itself, a /health that is not the channel's key,
    # a dead address: none counts
    assert proven == [(good.pub, ("127.0.0.1", port))]
    assert again == []


def test_one_endpoint_per_address_before_a_second_and_at_most_eight():
    ends = [("198.51.100.1", p) for p in range(1, 51)] + [("198.51.100.2", 7), ("2001:db8::1", 9)]
    picked = relay_admit._pick(ends, relay_admit.VERIFY_MAX)
    assert picked[:3] == [("198.51.100.1", 1), ("198.51.100.2", 7), ("2001:db8::1", 9)]
    assert picked[3:] == [("198.51.100.1", p) for p in range(2, 7)]
    assert len(relay_admit._pick(ends * 3, 6)) == 6
    # an IPv6 subscriber's /64 is one address, whatever its 2^64 hosts
    v6 = [(f"2001:db8:0:1::{i:x}", 1) for i in range(1, 30)] + [("2001:db8:0:2::1", 1)]
    assert relay_admit._pick(v6, 2) == [("2001:db8:0:1::1", 1), ("2001:db8:0:2::1", 1)]


def test_fifty_ports_of_one_address_hide_no_relay_behind_them():
    """A third party announcing a client's invite from fifty ports cannot sign
    its voucher: the flood proves nothing, the relay elsewhere is still
    found — the count fails open, never refusing a victim."""
    async def scene():
        good = Node("good")
        async with _relay(good, host="127.0.0.2") as real:
            flood = [("127.0.0.1", _free_port()) for _ in range(50)]
            return await relay_admit.proven_relays(flood + [("127.0.0.2", real.port)],
                                                   CLIENT.pub), good, real
    proven, good, real = asyncio.run(scene())
    assert proven == [(good.pub, ("127.0.0.2", real.port))]
    assert real.hits == 2                                   # its /health and its voucher


class TlsListener:
    """A TLS server bound to `node`'s key that keeps every byte a client
    sends it after the handshake."""

    def __init__(self, node: Node):
        self.node, self.received, self.handshakes = node, [], 0

    async def _serve(self, reader, writer):
        self.handshakes += 1
        try:
            self.received.append(await asyncio.wait_for(reader.read(65536), 5))
        except Exception:
            self.received.append(b"")
        writer.close()

    async def __aenter__(self):
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0,
                                                 ssl=tls_context(self.node))
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        self.server.close()
        await self.server.wait_closed()


def test_the_knock_reaches_the_client_and_no_one_else_reads_a_request():
    async def scene():
        stranger = Node("stranger")
        async with _client_surface() as client, TlsListener(stranger) as other, \
                _client_surface(says=stranger.pub) as liar, TlsListener(HOST) as itself:
            reached = await relay_admit.knock("127.0.0.1", client.port, CLIENT.pub, HOST.pub, frozenset)
            squatted = await relay_admit.knock("127.0.0.1", other.port, CLIENT.pub, HOST.pub, frozenset)
            lying = await relay_admit.knock("127.0.0.1", liar.port, CLIENT.pub, HOST.pub, frozenset)
            ours = await relay_admit.knock("127.0.0.1", itself.port, CLIENT.pub, HOST.pub, frozenset)
            nobody = await relay_admit.knock("127.0.0.1", _free_port(), CLIENT.pub, HOST.pub, frozenset)
        await asyncio.sleep(0)
        return reached, squatted, lying, ours, nobody, other, itself
    reached, squatted, lying, ours, nobody, other, itself = asyncio.run(scene())
    assert reached == relay_admit.Knock(True, False, None)
    # another node holds the port: the pin fails inside the handshake, and it
    # never reads a request line
    assert squatted.reachable is False and not squatted.same_router
    assert b"".join(other.received) == b"" and b"".join(itself.received) == b""
    assert lying == relay_admit.Knock(False, False, "identity mismatch")
    assert ours == relay_admit.Knock(None, True, relay_admit.OWN_ADDRESS)
    assert nobody.reachable is False and nobody.error


def test_no_knock_from_where_no_verdict_can_be_had(monkeypatch):
    async def scene():
        async with _client_surface() as client:
            monkeypatch.setattr(addrs, "is_internet_vantage", lambda host: False)
            lan = await relay_admit.knock("127.0.0.1", client.port, CLIENT.pub, HOST.pub, frozenset)
            monkeypatch.setattr(addrs, "is_internet_vantage", lambda host: True)
            own = await relay_admit.knock("127.0.0.1", client.port, CLIENT.pub, HOST.pub,
                                          lambda: frozenset({"127.0.0.1"}))
            return lan, own, client.hits
    lan, own, hits = asyncio.run(scene())
    assert lan == relay_admit.Knock(None, False, "source not globally routable")
    assert own == relay_admit.Knock(None, True, relay_admit.OWN_ADDRESS)
    assert hits == 0


def _age(table, key, left: float):
    """A remembered verdict with `left` seconds of its life to go."""
    until, what = table[key]
    table[key] = (time.monotonic() + left, what)


def test_the_remembered_verdicts_expire_stay_bounded_and_die_with_the_process(monkeypatch):
    monkeypatch.setattr(relay_admit, "TABLE_MAX", 5)

    async def scene():
        admissions = relay_admit.Admissions(own_pubkey=lambda: HOST.pub)
        ended = []
        for i in range(8):
            admissions.opened(f"k{i}", "127.0.0.1", None, ended.append)
            admissions._refuse(f"k{i}", admissions._slots[f"k{i}"], relay_admit.refusal(
                relay_admit.TOO_MANY, relays=4))
        assert len(admissions._refused) == 5 and admissions.refused("k0") is None
        assert admissions.refused("k7")["retry_after"] == relay_admit.REFUSAL_TTL
        _age(admissions._refused, "k7", 9.5)
        assert admissions.refused("k7")["retry_after"] == 10
        _age(admissions._refused, "k7", -1)
        assert admissions.refused("k7") is None and "k7" not in admissions._refused
        assert [f["type"] for f in ended] == [relay_admit.FRAME_TYPE] * 8
        assert relay_admit.Admissions(own_pubkey=lambda: HOST.pub).refused("k6") is None
    asyncio.run(scene())


def test_a_pass_spares_the_knock_for_a_day_and_a_stream_dropped_before_it_does_not(monkeypatch):
    async def scene():
        knocks = []

        async def knock(*args):
            knocks.append(args[:2])
            return relay_admit.Knock(False, False, "ConnectionRefusedError")
        monkeypatch.setattr(relay_admit, "knock", knock)
        admissions = relay_admit.Admissions(own_pubkey=lambda: HOST.pub)
        # dropped before its knock was answered: knocked at the next dial
        admissions.opened(CLIENT.pub, "198.51.100.7", 4000, lambda f: None)
        admissions.closed(CLIENT.pub)
        await asyncio.sleep(0)
        assert CLIENT.pub not in admissions._passed
        admissions.opened(CLIENT.pub, "198.51.100.7", 4000, lambda f: None)
        await _checked(admissions)
        admissions.closed(CLIENT.pub)
        admissions.opened(CLIENT.pub, "198.51.100.7", 4000, lambda f: None)
        await _checked(admissions)
        admissions.closed(CLIENT.pub)
        spared = len(knocks)
        _age(admissions._passed, CLIENT.pub, -1)                      # a day on
        admissions.opened(CLIENT.pub, "198.51.100.7", 4000, lambda f: None)
        await _checked(admissions)
        return spared, knocks
    spared, knocks = asyncio.run(scene())
    assert spared == 1 and knocks == [("198.51.100.7", 4000)] * 2


# ---------------------------------------------------------------------------
# The two relay surfaces
# ---------------------------------------------------------------------------

class Dial:
    """One wake-stream dial: its status, its refusal's body, or its stream."""

    def __init__(self, status, body=None, headers=None, lines=None, close=None):
        self.status, self.body = status, body
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self._lines, self._close = lines, close

    async def event(self):
        """The stream's next line that says something; None at its end."""
        async for line in self._lines:
            if line:
                return line
        return None

    async def close(self):
        if self._close:
            await self._close()


def _query(who: Node, *, port=None, voucher=True, sig_for: str = None, instance: str = "a" * 16,
           pubkey: str = None, invite: str = None) -> dict:
    ts, until = int(time.time()), int(time.time()) + 3600
    pubkey = pubkey or who.pub
    q = {"pubkey": pubkey, "ts": str(ts), "instance": instance,
         "sig": who.key.sign(f"wake_subscribe:{ts}:{sig_for or HOST.pub}:{pubkey}".encode()).hex()}
    if voucher:
        q.update(invite=invite or who.invite, voucher_until=str(until),
                 voucher_sig=who.key.sign(voucher_payload(who.pub, HOST.pub, until).encode()).hex())
    if port is not None:
        q["port"] = str(port)
    return q


class LauncherRelay:
    """The launcher's sync server, its wake stream served over its own key."""

    def __init__(self, monkeypatch, friend: bool):
        self.srv = SyncServer("unused", port=0, node_id=HOST.pub, account_info={
            "public_key_hex": HOST.pub, "username": HOST.name, "invite_code": HOST.invite})
        self.srv._chat_service = SimpleNamespace(
            friend_for_key=lambda key: {"id": 1, "is_blocked": False} if friend else None,
            update_friend_last_seen=lambda key: None)
        self.srv._relay_enabled = lambda: True
        self.gate_calls = 0

        self.gate_wait = None

        async def unverified(request, pubkey):
            self.gate_calls += 1
            if self.gate_wait is not None:
                await self.gate_wait.wait()
            return None
        self.srv._unverified_relay_client = unverified
        self.admissions = self.srv.admissions
        self.surface = Surface(HOST, [("GET", "/api/relay/wake-stream", self.srv.handle_wake_stream),
                                      ("GET", "/api/relay/voucher", self.srv.handle_relay_voucher)])

    def make_full(self):
        self.srv._relay_cap = 0

    async def voucher(self, **query):
        import aiohttp
        ctx = ssl.create_default_context()
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=ctx)) as session:
            async with session.get(f"https://127.0.0.1:{self.port}/api/relay/voucher",
                                   params=query) as resp:
                return resp.status, await resp.json()

    def clients(self):
        return dict(self.srv._relay_clients)

    async def __aenter__(self):
        await self.surface.__aenter__()
        self.port = self.surface.port
        return self

    async def __aexit__(self, *exc):
        # A stream whose client left is noticed only at its next keepalive:
        # end them, or the server's shutdown waits for it.
        for key in self.srv._wake.keys():
            self.srv._wake.close(key)
        await self.surface.__aexit__()

    async def dial(self, query: dict) -> Dial:
        import aiohttp
        ctx = ssl.create_default_context()
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        session = aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=ctx))
        resp = await session.get(f"https://127.0.0.1:{self.port}/api/relay/wake-stream", params=query)
        if resp.status != 200:
            body = await resp.json()
            headers = dict(resp.headers)
            resp.release()
            await session.close()
            return Dial(resp.status, body, headers)

        async def lines():
            async for raw in resp.content:
                yield raw.decode().strip()

        async def close():
            resp.close()
            await session.close()
        return Dial(200, headers=dict(resp.headers), lines=lines(), close=close)


class DockerRelay:
    """The Docker node's route, called as the peer app calls it."""

    def __init__(self, monkeypatch, friend: bool):
        from routers import peer_chat
        import routers.settings as settings_router
        from desktop.p2p import peer_auth
        self.peer_chat = peer_chat
        self.gate_calls, self.gate_wait = 0, None
        svc = SimpleNamespace(
            friend_for_key=lambda key: {"id": 1, "is_blocked": False} if friend else None,
            update_friend_last_seen=lambda key: None)

        async def lane(fn, *args, **kwargs):
            return fn(*args, **kwargs)
        monkeypatch.setattr(peer_chat, "get_peer_chat", lambda: svc)
        monkeypatch.setattr(peer_chat, "in_chat_lane", lane)
        monkeypatch.setattr(peer_chat, "resolve_identity", lambda s: {
            "public_key_hex": HOST.pub, "username": HOST.name, "invite_code": HOST.invite})
        monkeypatch.setattr(peer_chat, "_wake", WakeRegistry())
        monkeypatch.setattr(peer_chat, "_relay_clients", {})
        monkeypatch.setattr(peer_chat, "_relay_cap", peer_chat.RELAY_CAP_BASE)
        monkeypatch.setattr(peer_chat, "_relay_count_said", 0)
        monkeypatch.setattr(peer_chat, "_subscribe_hook", None)
        monkeypatch.setattr(peer_chat, "_client_announce_cb", None)
        monkeypatch.setattr(peer_chat, "_client_withdraw_cb", None)
        monkeypatch.setattr(peer_chat, "_own_addresses", frozenset)
        monkeypatch.setattr(settings_router, "_read", lambda key: key == "p2p.relay_enabled")
        monkeypatch.setattr(settings_router, "notify_identity_subscribers", lambda: None)
        self.admissions = relay_admit.Admissions(own_pubkey=lambda: HOST.pub)
        monkeypatch.setattr(peer_chat, "admissions", self.admissions)
        relay = self

        class _Gate:
            async def admit(self, pk, cert, proof, addr):
                relay.gate_calls += 1
                if relay.gate_wait is not None:
                    await relay.gate_wait.wait()
                return SimpleNamespace(status="verified")
        monkeypatch.setattr(peer_chat, "_identity_gate", lambda: _Gate())
        monkeypatch.setattr(peer_auth, "decode_cert_bundle", lambda header: {"cert": {}, "proof": None})
        self.monkeypatch = monkeypatch

    def make_full(self):
        self.monkeypatch.setattr(self.peer_chat, "_relay_cap", 0)

    async def voucher(self, **query):
        answer = await self.peer_chat.relay_voucher(**query)
        if isinstance(answer, dict):
            return 200, answer
        return answer.status_code, json.loads(answer.body)

    def clients(self):
        return dict(self.peer_chat._relay_clients)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    async def dial(self, query: dict) -> Dial:
        request = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"), headers={})
        response = await self.peer_chat.wake_stream(request, **query)
        if getattr(response, "status_code", 200) != 200:
            return Dial(response.status_code, json.loads(response.body), dict(response.headers))
        frames = response.body_iterator

        async def lines():
            async for chunk in frames:
                yield chunk.strip()
        return Dial(200, headers=dict(response.headers), lines=lines(), close=frames.aclose)


@pytest.fixture(params=["launcher", "docker"])
def surface(request, monkeypatch):
    def make(friend: bool = False):
        return (LauncherRelay if request.param == "launcher" else DockerRelay)(monkeypatch, friend)
    return make


async def _checked(admissions, pubkey: str = CLIENT.pub):
    """The key's checks, to their end."""
    slot = admissions._slots.get(pubkey)
    if slot is not None and slot.task is not None:
        await asyncio.wait({slot.task}, timeout=10)


def test_a_client_that_answers_the_knock_is_let_go_and_its_next_dial_is_a_409(surface):
    async def scene():
        async with surface() as relay, _client_surface() as client:
            stream = await relay.dial(_query(CLIENT, port=client.port))
            assert stream.status == 200 and await stream.event() == ": connected"
            last = await stream.event()
            assert await stream.event() is None
            await stream.close()
            assert relay.clients() == {}
            gate = relay.gate_calls
            relay.make_full()
            again = await relay.dial(_query(CLIENT, port=client.port))
            forged = await relay.dial(_query(CLIENT, port=client.port, sig_for=CLIENT.pub))
            return last, again, forged, gate, relay.gate_calls, client
    last, again, forged, gate, gate_after, client = asyncio.run(scene())
    seen_at = f"127.0.0.1:{client.port}"
    frame = json.loads(last[len("data:"):])
    assert frame == {"type": "relay_refused", "reason": "reachable", "seen_at": seen_at,
                     "retry_after": 3600,
                     "error": f"This node reached you at {seen_at} — you need no relay."}
    # the next dial: the same words, before room (the relay is full now) and
    # before the gate; the knock is not made again
    assert again.status == 409
    assert {k: again.body[k] for k in ("reason", "seen_at", "error")} == \
        {k: frame[k] for k in ("reason", "seen_at", "error")}
    assert 3590 <= again.body["retry_after"] <= 3600
    assert again.headers["retry-after"] == str(again.body["retry_after"])
    assert gate_after == gate and client.hits == 1
    # nobody without the key learns of the refusal
    assert forged.status == 403 and forged.body == {"error": "invalid signature"}


def test_a_client_that_does_not_answer_keeps_its_slot_and_is_not_knocked_again_for_a_day(surface):
    async def scene():
        async with surface() as relay, _client_surface(says=Node("someone").pub) as other:
            first = await relay.dial(_query(CLIENT, port=other.port))
            assert await first.event() == ": connected"
            await _checked(relay.admissions)
            kept = CLIENT.pub in relay.clients()
            await first.close()
            await asyncio.sleep(0.1)
            second = await relay.dial(_query(CLIENT, port=other.port))
            assert await second.event() == ": connected"
            await _checked(relay.admissions)
            await second.close()
            return kept, other.hits
    kept, hits = asyncio.run(scene())
    assert kept and hits == 1


@pytest.mark.parametrize("port", [None, "", "0", "65536", "abc", "-5"])
def test_no_port_or_a_port_that_is_none_is_never_knocked_and_ends_nothing(surface, port):
    async def scene():
        async with surface() as relay:
            stream = await relay.dial(_query(CLIENT, port=port))
            assert stream.status == 200 and await stream.event() == ": connected"
            await _checked(relay.admissions)
            slot = relay.admissions._slots[CLIENT.pub]
            passed = CLIENT.pub in relay.admissions._passed
            await stream.close()
            return slot.task, passed
    task, passed = asyncio.run(scene())
    assert task is None and passed


def test_a_friends_bare_stream_is_never_checked(surface):
    async def scene():
        async with surface(friend=True) as relay, _client_surface() as client:
            stream = await relay.dial(_query(CLIENT, port=client.port, voucher=False))
            assert await stream.event() == ": connected"
            await asyncio.sleep(0.2)
            slots = dict(relay.admissions._slots)
            await stream.close()
            return slots, client.hits
    slots, hits = asyncio.run(scene())
    assert slots == {} and hits == 0


def test_past_k_plus_one_other_relays_the_slot_ends_and_a_set_that_did_not_grow_is_not_counted_again(
        surface):
    async def scene():
        nodes = [Node(f"relay{i}") for i in range(4)]
        relays = [_relay(n) for n in nodes]
        async with surface() as relay, relays[0] as r0, relays[1] as r1, relays[2] as r2, relays[3] as r3:
            stream = await relay.dial(_query(CLIENT))
            assert await stream.event() == ": connected"
            ends = [("127.0.0.1", r.port) for r in (r0, r1, r2)]
            relay.admissions.announced(CLIENT.pub, ends)          # the admission's announce
            await _checked(relay.admissions)
            kept = CLIENT.pub in relay.clients()
            hits = [r.hits for r in (r0, r1, r2)]
            relay.admissions.announced(CLIENT.pub, ends)          # a re-announce: nobody new
            await _checked(relay.admissions)
            again = [r.hits for r in (r0, r1, r2)]
            relay.admissions.announced(CLIENT.pub, ends + [("127.0.0.1", r3.port)])
            await _checked(relay.admissions)
            last = await stream.event()
            assert await stream.event() is None
            await stream.close()
            refused = await relay.dial(_query(CLIENT))
            return kept, hits, again, last, refused
    kept, hits, again, last, refused = asyncio.run(scene())
    assert kept and hits == [2, 2, 2] and again == hits     # three others are within the bound
    frame = json.loads(last[len("data:"):])
    assert frame["type"] == "relay_refused" and frame["reason"] == "too_many_relays"
    assert frame["relays"] == 4
    assert frame["error"] == ("4 other relays already carry you (three are enough) — "
                              "this one stays free for a node that needs one.")
    assert refused.status == 409 and refused.body["reason"] == "too_many_relays"


def test_the_relay_counts_never_itself(surface):
    """A re-announce's replies hold the relay's own endpoint: it proves the
    voucher too, and is skipped by its key."""
    async def scene():
        async with surface() as relay, _relay(HOST) as itself:
            stream = await relay.dial(_query(CLIENT))
            assert await stream.event() == ": connected"
            ends = [("127.0.0.1", itself.port)]
            relay.admissions.announced(CLIENT.pub, ends)
            await _checked(relay.admissions)
            alive = CLIENT.pub in relay.clients()
            await stream.close()
            return alive, itself.hits
    alive, hits = asyncio.run(scene())
    assert alive and hits == 2


# ---------------------------------------------------------------------------
# The client
# ---------------------------------------------------------------------------

def _ident(who: Node):
    return cc.ClientIdentity(public_key_hex=who.pub, username=who.name, invite_code=who.invite,
                             sign=who.key.sign, cert_bundle=lambda: None)


# The voucher book's store, room for every relay: the book itself is
# tests/p2p/test_relay_voucher_db.py's, on its real SQL.
_ROOMY_BOOK = SimpleNamespace(vouch_relay=lambda client, relay, how, until, places, at, now: until,
                              vouched_relays=lambda client, now: [])


def _client(port: int):
    client = cc.ChatClient(_ROOMY_BOOK, identity=lambda: _ident(CLIENT), announce_port=lambda: port)
    client.running = True
    client.said = []

    async def write(values, notify=None):
        client.said.append(values)
    client._write_settings = write
    return client


def test_a_peer_relays_refusal_lets_it_go_and_the_knock_itself_turned_the_verdict(monkeypatch):
    """End to end on the wire: the client dials a launcher relay with its
    voucher and its port, the relay's knock reaches the client's surface —
    whose passive tell turns the verdict — and its last frame lets the relay
    go for an hour; the next dial is the 409, read alike."""
    async def scene():
        relay = LauncherRelay(monkeypatch, friend=False)
        tell = SyncServer("unused")                     # the launcher's passive tell, as it runs

        def inbound(request):
            tell._note_inbound(request.remote, request.headers.get("Host"))
        async with relay, _client_surface(on_request=inbound) as surface:
            client = _client(surface.port)
            tell.set_inbound_cb(client.note_inbound_reachable)
            client._relay_need = asyncio.Event()
            client.reachability = "cgnat"

            async def resolve():
                return None, ("127.0.0.1", relay.port)
            await asyncio.wait_for(client._relay_subscription_loop(HOST.pub, resolve, False), 20)
            first = client._relay_refused_until.pop(HOST.pub)
            await asyncio.wait_for(client._relay_subscription_loop(HOST.pub, resolve, False), 20)
            second = client._relay_refused_until.get(HOST.pub)
            return client, first, second, surface
    client, first, second, surface = asyncio.run(scene())
    seen_at = f"127.0.0.1:{surface.port}"
    assert client.reachability == "reachable" and client._relay_need.is_set()
    assert client.said[-1]["p2p.reachability"] == "reachable"
    assert client.said[-1]["p2p.reachability_detail"] == f"A relay reached this node at {seen_at}."
    assert time.time() + 3500 < first < time.time() + 3700
    assert second is not None and second <= first + 5      # the 409's retry is what was left
    assert surface.hits == 1                                 # the second dial was not knocked


class _MovingClient:
    """A client whose verdict was made at the router's mapping, `mapped`,
    and which names the port `named[0]` (the mapping's while it holds); its
    relays found through a DHT that names `relays`. Its passive tell is the
    launcher's sync server's, fed the knocks its surface reads."""

    def __init__(self, mapped: int, relays: list):
        self.named = [mapped]
        self.client = cc.ChatClient(_ROOMY_BOOK, identity=lambda: _ident(CLIENT),
                                    announce_port=lambda: self.named[0])
        client = self.client
        client.running, client.said = True, []
        client.reachability, client.verdict_port = "reachable", mapped

        async def lookup(capability):
            return list(relays)

        async def setting(key):
            return None

        async def write(values, notify=None):
            client.said.append(values)
        client.dht = SimpleNamespace(lookup_capability=lookup)
        client.setting, client._write_settings = setting, write
        self.tell = SyncServer("unused")
        self.tell.set_inbound_cb(client.note_inbound_reachable)

    def heard(self, request):
        self.tell._note_inbound(request.remote, request.headers.get("Host"))

    @staticmethod
    def found(relay):
        """The relay as the recruiter finds it: its /health, pinned."""
        relay.surface.app.router.add_route("GET", "/health", _health(HOST.pub))
        return relay

    async def start(self):
        client = self.client
        client._loop = asyncio.get_running_loop()
        client._recheck, client._relay_need = asyncio.Event(), asyncio.Event()

    async def lose_the_mapping(self, local: int):
        """The router refused the renewal: the node names its local port,
        and the runtime asks the verdict again (recheck_reachability)."""
        self.named[0] = local
        self.client.recheck_reachability()
        await asyncio.wait_for(self.client._relay_need.wait(), 10)


def test_a_lost_mapping_recruits_a_relay_whose_knock_reaches_the_port_named_and_the_need_ends(monkeypatch):
    """B-441, end to end: a verdict made at the mapping's port counts for
    nothing at the local port the node names once the mapping is lost — the
    relay need follows the port, and a relay is recruited with a voucher
    naming that port. The relay's knock there reaches the node: its passive
    tell, at the port the knock's Host names, makes it reachable there, and
    the relay lets it go; the need ends, and so do the subscriptions."""
    async def scene():
        relay = _MovingClient.found(LauncherRelay(monkeypatch, friend=False))
        moving = None
        async with relay, _client_surface(on_request=lambda r: moving.heard(r)) as surface:
            moving = _MovingClient(_free_port(), [("127.0.0.1", relay.port)])
            client = moving.client
            await moving.start()
            await client._relay_pass()
            before = (client._needs_relay(), dict(client._peer_relay_subs))
            await moving.lose_the_mapping(surface.port)
            lost = client._needs_relay(), client.reachable_at(surface.port)
            await client._relay_pass()                           # recruits: the need is real
            recruited = set(client._peer_relay_subs)
            client._relay_need.clear()
            await asyncio.wait_for(client._peer_relay_subs[HOST.pub], 20)   # the relay let it go
            after = (client.reachable_at(surface.port), client._needs_relay(),
                     client._relay_need.is_set(), HOST.pub in client._relay_refused_until)
            await client._relay_pass()
            return before, lost, recruited, after, client._peer_relay_subs, surface.hits
    before, lost, recruited, after, held, hits = asyncio.run(scene())
    assert before == (False, {})                      # reachable at the port it named: no relay
    assert lost == (True, False)                      # reachable only at another port: a relay needed
    assert recruited == {HOST.pub}
    assert after == (True, False, True, True) and hits == 1
    assert held == {}                                 # the need ended: nothing held


def test_a_lost_mapping_whose_knock_fails_is_carried_by_its_relay(monkeypatch):
    """B-441: the mapping lost, and nothing answers at the port the node
    names now — the relay's knock there fails, the relay keeps the slot and
    carries the node, which still needs it."""
    async def scene():
        relay = _MovingClient.found(LauncherRelay(monkeypatch, friend=False))
        checked = asyncio.Event()
        real = relay.admissions._pass

        def passed(pubkey, slot):
            real(pubkey, slot)
            checked.set()
        relay.admissions._pass = passed
        async with relay:
            moving = _MovingClient(_free_port(), [("127.0.0.1", relay.port)])
            client = moving.client
            await moving.start()
            await moving.lose_the_mapping(_free_port())        # nothing listens at the port named now
            await client._relay_pass()
            await asyncio.wait_for(checked.wait(), 20)         # the knock failed: passed
            carried = CLIENT.pub in relay.clients(), client._needs_relay()
            task = client._peer_relay_subs[HOST.pub]
            alive = not task.done()
            client.running = False
            relay.srv._wake.close(CLIENT.pub)
            await asyncio.wait_for(task, 20)
            return carried, alive
    assert asyncio.run(scene()) == ((True, True), True)


def test_an_inbound_request_counts_only_at_the_port_the_node_names():
    """The passive tell (B-441): a request reached the node at the port its
    Host names. It counts there only while that is the port the node names;
    a request naming another port, or none, moves nothing — and never takes
    a verdict away, whoever wrote its Host."""
    async def scene():
        client = _client(8801)
        client._relay_need = asyncio.Event()
        client.reachability, client.verdict_port = "cgnat", 8801
        client.note_inbound_reachable(28801)              # dialled at a port this node does not name
        client.note_inbound_reachable(None)               # its Host named none
        ignored = client.reachability, client._relay_need.is_set()
        client.note_inbound_reachable(8801)
        await asyncio.sleep(0)                            # the verdict's write, on the loop
        turned = client.reachability, client.verdict_port, client._relay_need.is_set()
        client.note_inbound_reachable(28801)              # a forged Host takes nothing away
        client.note_inbound_reachable(None)
        return ignored, turned, client.reachable_at(8801), len(client.said)
    ignored, turned, still, writes = asyncio.run(scene())
    assert ignored == ("cgnat", False)
    assert turned == ("reachable", 8801, True) and still and writes == 1


@pytest.mark.parametrize("status, port", [("cgnat", None), ("reachable", 28801)],
                         ids=["not reachable", "reachable at a port no longer named"])
def test_a_reachable_word_alone_never_turns_the_verdict_it_asks_the_probe_again(status, port):
    """The probe alone: the relay manager is not woken by a relay's word
    (P2P-OFFER-1's review F1 — a stranger's refusals, one per key it holds,
    would recruit again at their own pace), nor the verdict's consumers."""
    async def scene():
        client = _client(8801)
        client._recheck, client._relay_need = asyncio.Event(), asyncio.Event()
        client._loop = asyncio.get_running_loop()
        client.reachability, client.verdict_port = status, port
        await client._relay_refused(HOST.pub, {"reason": "reachable", "seen_at": "203.0.113.7:24680\n",
                                               "retry_after": 10 ** 9}, is_master=False)
        await asyncio.sleep(0)
        return client
    client = asyncio.run(scene())
    assert (client.reachability, client.verdict_port) == (status, port) and client.said == []
    assert client._recheck.is_set() and not client._relay_need.is_set()
    assert client._relay_refused_until[HOST.pub] <= time.time() + 24 * 3600 + 1


def test_the_masters_refusal_keeps_the_wake_channel_bare_for_its_retry(monkeypatch):
    from desktop.p2p import master_node
    monkeypatch.setattr(master_node, "MASTER_PUBKEY_HEX", HOST.pub)

    async def scene():
        client = _client(8801)
        client._relay_need = asyncio.Event()
        out = await client._handle_relay_frame(json.dumps(relay_admit.refusal(
            relay_admit.TOO_MANY, relays=5) | {"type": "relay_refused"}), {"id": 1}, HOST.pub,
            "127.0.0.1", 1)
        return client, out
    client, out = asyncio.run(scene())
    assert out == "refused"
    assert time.time() + 3500 < client._master_relay_denied_until < time.time() + 3700
    assert HOST.pub not in client._relay_refused_until


def test_an_older_relays_bare_409_is_a_failed_dial_as_before(monkeypatch):
    import aiohttp

    class Content:
        async def read(self, n):
            return b""

    class Resp:
        status, headers = 409, {}
        content = Content()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    client = _client(8801)

    class Session:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def get(self, url, headers=None, allow_redirects=True):
            assert "&port=8801" in url
            client.running = False
            return Resp()
    monkeypatch.setattr(aiohttp, "ClientSession", Session)
    monkeypatch.setattr(aiohttp, "TCPConnector", lambda **k: None)
    monkeypatch.setattr(cc, "pinned_ssl_context", lambda *a: None)

    async def resolve():
        return None, ("192.0.2.9", 1)
    asyncio.run(asyncio.wait_for(client._relay_subscription_loop(HOST.pub, resolve, False), 10))
    assert client._relay_refused_until == {}


@pytest.mark.parametrize("runtime", ["launcher", "docker"])
def test_a_friends_relay_that_is_not_relaying_says_off_and_the_client_lets_it_go(runtime, monkeypatch,
                                                                                  caplog):
    """B-43: a peer relay that is this client's friend and is not relaying
    answers the voucher's dial with the friend's chat stream, said `off`
    (X-Sautium-Relay) — on the wire, each surface served over TLS bound to
    the relay's key and dialled by the client's own pinned channel: the
    client lets that relay go for an hour, holds no stream on it, and says
    so."""
    import logging

    from tests.p2p.pinned_peer import DockerSurface

    async def dial(port: int):
        client = _client(8801)

        async def resolve():
            return None, ("127.0.0.1", port)
        await asyncio.wait_for(client._relay_subscription_loop(HOST.pub, resolve, False), 20)
        return client

    caplog.set_level(logging.INFO, logger=cc.__name__)
    if runtime == "launcher":
        relay = LauncherRelay(monkeypatch, friend=True)
        relay.srv._relay_enabled = lambda: False

        async def scene():
            async with relay:
                return await dial(relay.port)
        client = asyncio.run(scene())
    else:
        import p2p_app
        import routers.settings as settings_router
        DockerRelay(monkeypatch, friend=True)
        monkeypatch.setattr(settings_router, "_read", lambda key: False)     # p2p.relay_enabled off
        monkeypatch.setattr(p2p_app, "_log", SimpleNamespace(record=lambda **_k: None,
                                                             start=lambda: None, stop=lambda: None))
        surface = DockerSurface(tls_context(HOST))
        try:
            client = asyncio.run(dial(surface.port))
        finally:
            surface.close()
    assert time.time() + 3500 < client._relay_refused_until[HOST.pub] < time.time() + 3700
    assert any(f"Peer relay {HOST.pub[:8]}… refused us (HTTP 200) — released" in r.getMessage()
               for r in caplog.records)
    assert not any("wake stream connected" in r.getMessage() for r in caplog.records)


def test_the_relay_manager_wakes_on_a_verdict_that_changed():
    async def scene():
        client = _client(8801)
        client._relay_need = asyncio.Event()
        woke = []
        for status, detail, port in (("cgnat", "x", 8801), ("cgnat", "y", 8801),
                                     ("reachable", "probe", 8801), ("reachable", "probe", 28801)):
            await client._apply_reachability(status, detail, port)
            woke.append(client._relay_need.is_set())
            client._relay_need.clear()
        return woke
    # a verdict that moved its port is one that changed (B-441)
    assert asyncio.run(scene()) == [True, False, True, True]


# ---------------------------------------------------------------------------
# A Host its sender wrote (B-459); a stranger's relay keys (B-460) are
# tests/p2p/test_relay_voucher_db.py's, the voucher book being SQL
# ---------------------------------------------------------------------------

def test_a_forged_host_never_overturns_the_probes_no_it_asks_the_probe_again():
    """B-459: the probe at 8801 said no. A stranger who reaches the node at
    another port writes `Host: …:8801`: the passive tell does not turn the
    verdict there, it asks the probe once more — once, however many such
    requests come before the probe answers."""
    async def scene():
        client = _client(8801)
        client._loop = asyncio.get_running_loop()
        client._recheck, client._relay_need = asyncio.Event(), asyncio.Event()
        probes, answered = [], asyncio.Queue()

        async def probe(port):
            probes.append(port)
            return cc._ProbeResult(False, "master probe failed: no answer (seen as 198.51.100.7:8801)")

        async def rest(seconds):
            if seconds != 20:                              # the start's settling wait
                await client._recheck.wait()
            client._recheck.clear()
        write = client._write_settings

        async def written(values, notify=None):
            await write(values, notify)
            answered.put_nowait(values["p2p.reachability"])
        client._probe_reachability_via_master, client._rest = probe, rest
        client._write_settings = written
        loop = asyncio.create_task(client._reachability_loop())
        try:
            first = await asyncio.wait_for(answered.get(), 10)
            tell = SyncServer("unused")
            tell.set_inbound_cb(client.note_inbound_reachable)
            tell._note_inbound("203.0.113.9", "victim.example:8801")
            tell._note_inbound("203.0.113.9", "victim.example:8801")
            await asyncio.sleep(0)
            held = client.reachability, client.verdict_port
            second = await asyncio.wait_for(answered.get(), 10)
            return first, held, second, probes
        finally:
            loop.cancel()
    first, held, second, probes = asyncio.run(scene())
    assert first == "unreachable"
    assert held == ("unreachable", 8801)
    assert second == "unreachable" and probes == [8801, 8801]


def test_a_knock_where_the_probe_said_no_settles_through_the_probe():
    """The mapping came up after the probe's no at 8801, and a relay's knock
    reaches the node there: its tell asks the probe, whose yes is the
    verdict — a minute late at most (the master's per-key cooldown), never
    turned by the tell alone."""
    async def scene():
        client = _client(8801)
        client._recheck, client._relay_need = asyncio.Event(), asyncio.Event()
        answers = [cc._ProbeResult(False, "master probe failed"), cc._ProbeResult(True, "connected")]
        probes, answered = [], asyncio.Queue()

        async def probe(port):
            probes.append(port)
            return answers[len(probes) - 1]

        async def rest(seconds):
            if seconds != 20:
                await client._recheck.wait()
            client._recheck.clear()
        write = client._write_settings

        async def written(values, notify=None):
            await write(values, notify)
            answered.put_nowait(values["p2p.reachability"])
        client._probe_reachability_via_master, client._rest = probe, rest
        client._write_settings = written
        loop = asyncio.create_task(client._reachability_loop())
        try:
            first = await asyncio.wait_for(answered.get(), 10)
            client.note_inbound_reachable(8801)
            held = client.reachability
            second = await asyncio.wait_for(answered.get(), 10)
            return first, held, second, client.reachable_at(8801), probes
        finally:
            loop.cancel()
    first, held, second, reachable, probes = asyncio.run(scene())
    assert (first, held, second) == ("unreachable", "unreachable", "reachable")
    assert reachable and probes == [8801, 8801]


def test_forged_requests_while_the_probe_cools_down_ask_it_once():
    """The probe said no at 8801. A forged request there asks it again; the
    master's cooldown answers "asked lately", and the loop rests its minute.
    More forged requests in that minute ask nothing more: one ask per verdict
    said, never one probe per request."""
    async def scene():
        client = _client(8801)
        client._recheck, client._relay_need = asyncio.Event(), asyncio.Event()
        probes, rests = [], asyncio.Queue()

        async def probe(port):
            probes.append(port)
            if len(probes) == 1:
                return cc._ProbeResult(False, "master probe failed")
            return cc._ProbeResult(None, "master probe on cooldown", retry_soon=True, asked_lately=True)

        async def rest(seconds):
            rests.put_nowait(seconds)
            if seconds != 20:
                await client._recheck.wait()
            client._recheck.clear()
        client._probe_reachability_via_master, client._rest = probe, rest
        loop = asyncio.create_task(client._reachability_loop())
        try:
            while await asyncio.wait_for(rests.get(), 10) != 6 * 3600:
                pass                                       # the probe's no said, the cadence's rest
            client.note_inbound_reachable(8801)
            assert await asyncio.wait_for(rests.get(), 10) == 60       # asked lately: the minute
            for _ in range(5):
                client.note_inbound_reachable(8801)
                await asyncio.sleep(0.05)
            return list(probes), client.reachability
        finally:
            loop.cancel()
    assert asyncio.run(scene()) == ([8801, 8801], "unreachable")


def test_a_probe_without_vantage_leaves_its_no_standing():
    """The probe said no at 8801, and the next one found no vantage there (the
    master away): the last probe that could see decides, so a request naming
    8801 asks again and turns nothing."""
    async def scene():
        client = _client(8801)
        client._recheck, client._relay_need = asyncio.Event(), asyncio.Event()
        await client._apply_reachability("unreachable", "master probe failed", 8801, refuted=True)
        await client._apply_reachability("unknown", "master probe: no vantage answered", 8801,
                                         refuted=None)
        client.note_inbound_reachable(8801)
        for _ in range(5):
            await asyncio.sleep(0)
        return client.reachable_at(8801), client._recheck.is_set(), client.said[-1]["p2p.reachability"]
    assert asyncio.run(scene()) == (False, True, "unknown")


@pytest.mark.parametrize("verdict, said_at", [
    ("no vantage", 8801),          # the probe could not look: the tell is the only evidence
    ("no", 8802),                  # its no was at a port the node no longer names
])
def test_the_tell_still_turns_a_verdict_the_probe_did_not_refute_at_that_port(verdict, said_at):
    async def scene():
        client = _client(8801)
        client._recheck, client._relay_need = asyncio.Event(), asyncio.Event()
        await client._apply_reachability("cgnat", "heuristic", said_at, refuted=verdict == "no")
        client.note_inbound_reachable(8801)
        for _ in range(5):                         # the tell's verdict, said on the loop
            await asyncio.sleep(0)
        return client.reachable_at(8801), client._recheck.is_set(), client.said[-1]["p2p.reachability"]
    assert asyncio.run(scene()) == (True, False, "reachable")


# ---------------------------------------------------------------------------
# The DHT's replies
# ---------------------------------------------------------------------------

def test_an_announces_replies_reach_the_relay_and_leave_no_buffer(monkeypatch):
    from desktop.p2p import dht_service

    class Hash:
        def __init__(self, raw):
            self.raw = raw

        def to_string(self):
            return self.raw

    class Reply:
        def __init__(self, raw, peers):
            self.info_hash, self._peers = Hash(raw), peers

        def peers(self):
            return self._peers
    monkeypatch.setattr(dht_service, "lt", SimpleNamespace(
        external_ip_alert=type("Ext", (), {}), dht_get_peers_reply_alert=Reply))

    async def scene():
        dht = dht_service.DHTService(sharing_enabled=lambda: True)
        heard = []
        dht.set_client_announcers_listener(lambda invite, peers: heard.append((invite, peers)))
        await dht.announce_client(CLIENT.invite, CLIENT.pub)
        ours = dht_service.relayed_infohash(CLIENT.pub)
        # the invite's own replies are the senders': the count reads the key's
        dht._handle_alert(Reply(dht_service.user_infohash(CLIENT.invite), [("198.51.100.8", 8)]))
        dht._handle_alert(Reply(ours, [("198.51.100.1", 1), ("198.51.100.2", 2)]))
        dht._handle_alert(Reply(b"\x01" * 20, [("198.51.100.3", 3)]))       # a key nobody looks up
        buffers = dict(dht._lookup_buffers)
        dht.withdraw_client(CLIENT.invite, CLIENT.pub)
        dht._handle_alert(Reply(ours, [("198.51.100.4", 4)]))
        # a lookup in flight still gathers its replies
        fut = asyncio.get_running_loop().create_future()
        dht._pending_lookups[(b"\x02" * 20).hex()] = [(fut, False)]
        dht._handle_alert(Reply(b"\x02" * 20, [("198.51.100.5", 5)]))
        return heard, buffers, fut.result()
    heard, buffers, looked_up = asyncio.run(scene())
    assert heard == [(CLIENT.pub, [("198.51.100.1", 1), ("198.51.100.2", 2)])]
    assert buffers == {}
    assert looked_up == [("198.51.100.5", 5)]


def test_a_refusal_that_lands_while_a_dial_waits_on_the_gate_ends_that_dial_too(surface):
    async def scene():
        async with surface() as relay:
            first = await relay.dial(_query(CLIENT))
            assert await first.event() == ": connected"
            relay.gate_wait = asyncio.Event()
            late = asyncio.create_task(relay.dial(_query(CLIENT, instance="b" * 16)))
            while relay.gate_calls < 2:
                await asyncio.sleep(0.01)
            slot = relay.admissions._slots[CLIENT.pub]
            relay.admissions._refuse(CLIENT.pub, slot,
                                     relay_admit.refusal(relay_admit.TOO_MANY, relays=4))
            relay.gate_wait.set()
            answered = await asyncio.wait_for(late, 10)
            await first.close()
            return answered
    answered = asyncio.run(scene())
    assert answered.status == 409 and answered.body["reason"] == "too_many_relays"


def test_clients_checked_side_by_side_take_no_more_than_the_relays_room(surface, monkeypatch):
    """The room is read again after the identity's check: the first back
    takes the one place."""
    others = [Node(f"client-{i}") for i in range(3)]

    async def scene():
        async with surface() as relay:
            relay.gate_wait = asyncio.Event()
            if hasattr(relay, "srv"):
                relay.srv._relay_cap = 1
            else:
                monkeypatch.setattr(relay.peer_chat, "_relay_cap", 1)
            dials = [asyncio.create_task(relay.dial(_query(who))) for who in others]
            while relay.gate_calls < len(others):
                await asyncio.sleep(0.01)
            relay.gate_wait.set()
            answers = await asyncio.wait_for(asyncio.gather(*dials), 10)
            held = len(relay.clients())
            for one in answers:
                if one.status == 200:
                    assert await one.event() == ": connected"
                    await one.close()
            return sorted(a.status for a in answers), held
    statuses, held = asyncio.run(scene())
    assert statuses == [200, 429, 429] and held == 1


def test_a_key_has_one_spelling_and_a_slot_one_invite(surface):
    async def scene():
        async with surface() as relay:
            shouted = await relay.dial(_query(CLIENT, pubkey=CLIENT.pub.upper()))
            first = await relay.dial(_query(CLIENT))
            assert await first.event() == ": connected"
            _, hashed = CLIENT.invite.split("#")
            renamed = await relay.dial(_query(CLIENT, instance="b" * 16, invite=f"someone#{hashed}"))
            await first.close()
            return shouted, renamed
    shouted, renamed = asyncio.run(scene())
    assert (shouted.status, shouted.body) == (400, {"error": "invalid pubkey"})
    assert renamed.status == 403 and renamed.body == {"error": "invite differs from the one announced here"}


def test_a_relay_that_proves_only_later_is_counted_at_the_next_re_announce():
    """Its endpoint first answered while its slot was not open yet: the same
    endpoint, proving now, is counted at a later re-announce, not forgotten
    as already seen."""
    async def scene():
        nodes = [Node(f"r{i}") for i in range(4)]
        state = {"carries": False}

        async def voucher(_request):
            if not state["carries"]:
                return web.json_response({"error": "no such client"}, status=404)
            return web.json_response(_voucher(nodes[3].pub))
        late = Surface(nodes[3], [("GET", "/health", _health(nodes[3].pub)),
                                  ("GET", "/api/relay/voucher", voucher)])
        async with _relay(nodes[0]) as a, _relay(nodes[1]) as b, _relay(nodes[2]) as c, late:
            admissions = relay_admit.Admissions(own_pubkey=lambda: HOST.pub)
            ended = []
            admissions.opened(CLIENT.pub, "127.0.0.1", None, ended.append)
            ends = [("127.0.0.1", s.port) for s in (a, b, c, late)]
            admissions.announced(CLIENT.pub, ends)
            await _checked(admissions)
            slot = admissions._slots[CLIENT.pub]
            first = (len(slot.proven), list(slot.unproven), list(ended))
            state["carries"] = True
            slot.counted_at -= relay_admit.RECOUNT_MIN          # the next re-announce
            admissions.announced(CLIENT.pub, ends)
            await _checked(admissions)
            return first, ended
    (proven, unproven, ended_then), ended = asyncio.run(scene())
    assert proven == 3 and len(unproven) == 1 and ended_then == []
    assert [f["reason"] for f in ended] == ["too_many_relays"]


def test_an_unproven_announcer_seen_again_is_counted_at_most_every_few_minutes(monkeypatch):
    async def scene():
        counts = []

        async def proven(endpoints, client, **kw):
            counts.append(list(endpoints))
            return []
        monkeypatch.setattr(relay_admit, "proven_relays", proven)
        admissions = relay_admit.Admissions(own_pubkey=lambda: HOST.pub)
        admissions.opened(CLIENT.pub, "127.0.0.1", None, lambda f: None)
        ghost = [("198.51.100.9", 8801)]
        admissions.announced(CLIENT.pub, ghost)
        await _checked(admissions)
        admissions.announced(CLIENT.pub, ghost)          # the same re-announce's next reply
        await _checked(admissions)
        slot = admissions._slots[CLIENT.pub]
        slot.counted_at -= relay_admit.RECOUNT_MIN          # the next re-announce
        admissions.announced(CLIENT.pub, ghost)
        await _checked(admissions)
        monkeypatch.setattr(addrs, "is_internet_vantage", lambda host: not host.startswith("10."))
        admissions.announced(CLIENT.pub, [("10.0.0.5", 8801)])   # a LAN address: nobody dials it
        await _checked(admissions)
        return counts
    assert asyncio.run(scene()) == [[("198.51.100.9", 8801)]] * 2


def test_relays_admitted_at_once_let_the_key_go_at_the_re_announce_past_the_bound():
    """Five relays admit one key in the same second: none sees the others yet.
    At the re-announce each sees four others proving the voucher, and each
    lets it go; four relays — three others each — keep it."""
    async def scene(n):
        nodes = [Node(f"race{i}") for i in range(n)]
        surfaces = [_relay(node) for node in nodes]
        entered = [await s.__aenter__() for s in surfaces]
        try:
            ends = [("127.0.0.1", s.port) for s in entered]
            ended = []
            relays = []
            for node in nodes:
                admissions = relay_admit.Admissions(own_pubkey=lambda pub=node.pub: pub)
                admissions.opened(CLIENT.pub, "127.0.0.1", None, ended.append)
                admissions.announced(CLIENT.pub, [])          # the first count: nobody yet
                relays.append(admissions)
            for admissions in relays:
                admissions.announced(CLIENT.pub, ends)        # the re-announce
            for admissions in relays:
                await _checked(admissions)
            return [f["relays"] for f in ended]
        finally:
            for s in surfaces:
                await s.__aexit__()
    assert asyncio.run(scene(5)) == [4] * 5
    assert asyncio.run(scene(4)) == []


def test_the_masters_refusal_makes_the_next_dial_bare_and_its_address_stays_good(monkeypatch):
    import aiohttp
    from desktop.p2p import master_node
    monkeypatch.setattr(master_node, "MASTER_PUBKEY_HEX", HOST.pub)
    body = json.dumps(relay_admit.refusal(relay_admit.REACHABLE, seen_at="203.0.113.7:24680")).encode()
    urls, failed_then = [], {}

    class Content:
        def __init__(self):
            self.left = body

        async def read(self, n):
            out, self.left = self.left[:n], self.left[n:]
            return out

    class Resp:
        status, headers = 409, {}

        def __init__(self):
            self.content = Content()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    client = _client(8801)
    client.store = SimpleNamespace(kept_for=lambda pk: False)
    client.reachability = "cgnat"
    client._recheck, client._relay_need = asyncio.Event(), asyncio.Event()

    class Session:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def get(self, url, headers=None, allow_redirects=True):
            urls.append(url)
            if len(urls) == 2:
                failed_then.update(client._master_failed)
                client.running = False
            return Resp()
    monkeypatch.setattr(aiohttp, "ClientSession", Session)
    monkeypatch.setattr(aiohttp, "TCPConnector", lambda **k: None)
    monkeypatch.setattr(cc, "pinned_ssl_context", lambda *a: None)

    async def resolve():
        return {"id": 1, "public_key_hex": HOST.pub}, ("192.0.2.9", 8801)

    async def scene():
        client._loop = asyncio.get_running_loop()
        await asyncio.wait_for(client._relay_subscription_loop(HOST.pub, resolve, True), 30)
    asyncio.run(scene())
    assert "voucher_sig" in urls[0] and "&port=8801" in urls[0]
    assert "voucher_sig" not in urls[1]
    assert failed_then == {} and client._recheck.is_set()


def test_a_want_all_lookup_still_gathers_every_reply(monkeypatch):
    from desktop.p2p import dht_service

    class Hash:
        def __init__(self, raw):
            self.raw = raw

        def to_string(self):
            return self.raw

    class Reply:
        def __init__(self, raw, peers):
            self.info_hash, self._peers = Hash(raw), peers

        def peers(self):
            return self._peers
    monkeypatch.setattr(dht_service, "lt", SimpleNamespace(
        external_ip_alert=type("Ext", (), {}), dht_get_peers_reply_alert=Reply))

    async def scene():
        dht = dht_service.DHTService(sharing_enabled=lambda: True)
        key = b"\x03" * 20
        fut = asyncio.get_running_loop().create_future()
        dht._pending_lookups[key.hex()] = [(fut, True)]
        dht._handle_alert(Reply(key, [("198.51.100.1", 1)]))
        dht._handle_alert(Reply(key, [("198.51.100.2", 2)]))
        return fut.done(), sorted(dht._lookup_buffers[key.hex()])
    assert asyncio.run(scene()) == (False, [("198.51.100.1", 1), ("198.51.100.2", 2)])


def test_a_friend_refused_here_keeps_its_chat_stream_and_a_stranger_meets_the_409(surface):
    async def scene():
        async with surface(friend=True) as relay:
            first = await relay.dial(_query(CLIENT))
            assert await first.event() == ": connected"
            relay.admissions._refuse(CLIENT.pub, relay.admissions._slots[CLIENT.pub],
                                     relay_admit.refusal(relay_admit.TOO_MANY, relays=4))
            last = await first.event()
            await first.close()
            again = await relay.dial(_query(CLIENT, instance="b" * 16))
            said = again.status, again.headers.get("x-sautium-relay"), await again.event()
            slots = relay.clients()
            await again.close()
            return last, said, slots
    last, said, slots = asyncio.run(scene())
    assert json.loads(last[len("data:"):])["reason"] == "too_many_relays"
    assert said == (200, "off", ": connected") and slots == {}


def test_the_lane_gives_the_keys_every_other_turn_and_never_holds_them_for_the_music():
    from desktop.p2p import dht_service, load_meter
    spacing, pace = 0.02, 6.0

    async def scene():
        lane = dht_service._TraversalLane(spacing, lambda: pace)
        lane.start()
        order, times = [], []

        async def take(side, n):
            for _ in range(n):
                at = await lane.slot(side)          # the grant's instant, not the caller's
                order.append(side)
                times.append((side, at))
        await asyncio.gather(take("keys", 6), take("tail", 3), take("own", 2))
        contended = list(order)
        order.clear()
        load_meter.listening.set(True)
        try:
            held_tail = asyncio.create_task(take("tail", 1))
            await asyncio.wait_for(take("keys", 3), 5)
            during = list(order)
        finally:
            load_meter.listening.set(False)
        await asyncio.wait_for(held_tail, 5)
        await lane.stop()
        return contended, during, times
    contended, during, times = asyncio.run(scene())
    # the node's own keys before its clients'; the keys every other turn
    # while the tail waits, and on their own floor while the tail's is paced
    assert contended[:2] == ["own", "tail"] and contended[2] == "own"
    assert contended.count("keys") == 6 and contended.count("tail") == 3
    assert during == ["keys"] * 3                               # the music holds the tail alone
    grants = [at for _, at in times]
    assert all(b >= a + spacing for a, b in zip(grants, grants[1:]))     # one floor for every grant
    tails = [at for side, at in times if side == "tail"]
    assert all(b >= a + spacing * pace for a, b in zip(tails, tails[1:]))
    keys = [at for side, at in times[:11] if side == "keys"]
    # the keys are never slowed to the tail's paced floor
    assert max(b - a for a, b in zip(keys, keys[1:])) < spacing * pace * 0.75


def test_a_closed_switch_holds_no_turn_and_the_lane_never_spins():
    """P2PManager.stop closes the listening switch first; a tail turn queued
    while HQPlayer played is granted then, instead of the lane looping on a
    hold that no longer waits."""
    from desktop.p2p import dht_service, load_meter

    async def scene():
        lane = dht_service._TraversalLane(0.0, lambda: 1.0)
        lane.start()
        load_meter.listening.set(True)
        tail = asyncio.create_task(lane.slot("tail"))
        await asyncio.sleep(0.05)
        assert not tail.done()
        load_meter.listening.close()
        try:
            await asyncio.wait_for(tail, 2)
            ticks = 0
            for _ in range(5):                                  # the loop still runs others
                await asyncio.sleep(0.01)
                ticks += 1
        finally:
            load_meter.listening.open()
            load_meter.listening.set(False)
            await lane.stop()
        return ticks
    assert asyncio.run(asyncio.wait_for(scene(), 5)) == 5


def test_a_client_let_go_is_not_announced_by_the_cycle(monkeypatch):
    from desktop.p2p import dht_service
    monkeypatch.setattr(dht_service, "MIN_ANNOUNCE_SPACING", 0.0)
    sent = []

    class Session:
        def status(self):
            return SimpleNamespace(dht_nodes=80)

        def dht_announce(self, sha1, port, flags):
            sent.append(sha1.to_string())

    async def scene():
        dht = dht_service.DHTService(sharing_enabled=lambda: True)
        await dht.announce_client(CLIENT.invite, CLIENT.pub)
        keys = dht._keys()
        dht.withdraw_client(CLIENT.invite, CLIENT.pub)            # let go mid-cycle
        dht._session, dht._running = Session(), True
        dht._lane.start()
        for key, side, still in keys:
            await dht._announce(key, side, still)
        await dht._lane.stop()
        return sent
    assert asyncio.run(scene()) == [dht_service.node_infohash()]


def test_a_relay_answers_by_its_clients_key_and_says_no_invite(surface):
    async def scene():
        async with surface() as relay:
            stream = await relay.dial(_query(CLIENT))
            assert await stream.event() == ": connected"
            by_key = await relay.voucher(pubkey=CLIENT.pub)
            other = await relay.voucher(pubkey=HOST.pub)
            by_invite = await relay.voucher(invite=CLIENT.invite)
            await stream.close()
            return by_key, other, by_invite
    (status, body), other, (istatus, ibody) = asyncio.run(scene())
    assert status == 200 and body["client_pubkey"] == CLIENT.pub and "invite_code" not in body
    assert body["relay_pubkey"] == HOST.pub and body["until"] > time.time()
    assert other[0] == 404
    assert istatus == 200 and ibody["invite_code"] == CLIENT.invite


def test_a_full_relays_keys_drip_on_the_lane_and_a_cycle_stays_inside_an_entrys_life(monkeypatch):
    """RELAY-ADMIT-1-PROPOSAL §13: a relay with RELAY_CAP_MAX slots keeps
    2 + 2×100 + its capabilities keys announced — on the lane's keys side,
    one per floor, never a burst at a cycle's start; under contention every
    other turn, so a cycle stretches to 2 × keys × floor, which must stay
    inside an entry's 45 min (30 min stays findable)."""
    from desktop.p2p import dht_service
    from desktop.p2p.sync_server import RELAY_CAP_MAX
    spacing = 0.002
    monkeypatch.setattr(dht_service, "MIN_ANNOUNCE_SPACING", spacing)
    monkeypatch.setattr(dht_service, "REANNOUNCE_INTERVAL", 0.05)
    clients = [Node(f"c{i}") for i in range(RELAY_CAP_MAX)]
    caps = ("relay", "mbdump", "lbdump", "lbslices")
    sent, granted = [], []

    class Session:
        def status(self):
            return SimpleNamespace(dht_nodes=80)

        def dht_announce(self, sha1, port, flags):
            sent.append(sha1)

    async def scene():
        dht = dht_service.DHTService(sharing_enabled=lambda: True)
        for c in clients:
            await dht.announce_client(c.invite, c.pub)          # registered, no session yet
        for cap in caps:
            dht._capabilities.add(cap)
        dht._user_invite_code = HOST.invite
        dht._session, dht._running, dht.bootstrapped = Session(), True, True
        slot = dht._lane.slot

        async def stamped(side):
            # The lane's own clock: a caller resumed late after its grant
            # (a loaded machine), then a prompt one, made a short gap here
            # while the lane kept its floor (B-282)
            at = await slot(side)
            granted.append(at)
            return at
        dht._lane.slot = stamped
        dht._lane.start()
        task = asyncio.create_task(dht._reannounce_keys())
        keys = len(dht._keys())
        while len(sent) < keys:
            await asyncio.sleep(0.01)
        dht._running = False
        task.cancel()
        await dht._lane.stop()
        return keys
    keys = asyncio.run(scene())
    assert keys == 2 + 2 * RELAY_CAP_MAX + len(caps) and len(granted) >= keys
    assert all(b >= a + spacing for a, b in zip(granted, granted[1:]))  # a drip, never a burst
    # The numbers the page states, at the real floor (3 s, the measured-safe 0.33/s):
    floor = 3.0
    assert keys * floor <= 15 * 60                              # alone: a cycle fits its 15 min
    assert 2 * keys * floor <= 30 * 60                          # contended: within 30 min, findable
    assert 1 / floor <= 1 / 3.0                                 # every announce, keys included, ≤ 0.33/s
