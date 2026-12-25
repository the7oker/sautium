"""The chat client both runtimes run (desktop/p2p/chat_client.py) as the
Docker backend builds and feeds it (backend/p2p_chat.py, main.py,
routers/p2p.py, p2p_app.py), on a real PostgreSQL built from the migrations
— skipped without a cluster; the network is faked where the other end is
another suite's subject (the peer surfaces' own tests).

Checked: a fresh node gets the Support contact once — pending, its token
and its key's fingerprint — and none when Support was removed or when it is
the master; the backend builds no client in launcher mode, none on the
master, and one otherwise; the backend's one LISTEN hands sautium_chat to
the client, which pushes a friend a reply was stored for at once; a message
relayed down a Docker node's stream is stored and its receipt sent, a
support warrant on it collects and sends nothing; a relay's receipt is
verified before a message counts as delivered; the verdict is written for
the Network screen and its consumers follow it — the DHT's own announces
and the relay role; an internet vantage's request is proof of reachability,
the bridge gateway's is not."""

import asyncio
import hashlib
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import psycopg2
import pytest

REPO = Path(__file__).resolve().parents[2]
for p in (REPO, REPO / "backend"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from desktop import node_identity  # noqa: E402
from desktop.p2p import chat_client as cc, chat_wire, master_node  # noqa: E402
from desktop.p2p.chat_service import ChatService  # noqa: E402

ed25519 = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ed25519")


def _who(name):
    key = ed25519.Ed25519PrivateKey.generate()
    raw = key.public_key().public_bytes_raw()
    return SimpleNamespace(key=key, pub=raw.hex(), name=name,
                           invite=node_identity.make_invite_code(name, raw))


ME, FRIEND, RELAY, MASTER = (_who(n) for n in ("me", "friend", "relay", "Sautium"))


@pytest.fixture
def conn(scratch_dsn):
    c = psycopg2.connect(scratch_dsn)
    c.autocommit = True
    with c.cursor() as cur:
        cur.execute("TRUNCATE friends CASCADE")
        cur.execute("DELETE FROM user_settings WHERE key LIKE 'p2p.%'")
    yield c
    c.close()


@pytest.fixture
def master(monkeypatch):
    """A test key in place of the shipped master's (both mirrors)."""
    import master_node as backend_master
    invite = node_identity.make_invite_code("Sautium", bytes.fromhex(MASTER.pub))
    for mod in (master_node, backend_master):
        monkeypatch.setattr(mod, "MASTER_PUBKEY_HEX", MASTER.pub)
        monkeypatch.setattr(mod, "MASTER_INVITE_CODE", invite)
    return invite


def _ident(who):
    return cc.ClientIdentity(public_key_hex=who.pub, username=who.name, invite_code=who.invite,
                             sign=who.key.sign, cert_bundle=lambda: None)


def _client(dsn, who=ME, **deps):
    store = ChatService(dsn, who.key.private_bytes_raw(), who.pub)
    client = cc.ChatClient(store, identity=lambda: _ident(who), announce_port=lambda: 8801, **deps)
    client.running = True
    return client


def _rows(conn, sql, args=()):
    with conn.cursor() as cur:
        cur.execute(sql, args)
        return cur.fetchall()


def test_a_fresh_node_gets_the_support_contact_once(conn, scratch_dsn, master):
    client = _client(scratch_dsn)
    asyncio.run(client._ensure_master_contact())
    asyncio.run(client._ensure_master_contact())
    rows = _rows(conn, "SELECT public_key_hex, source::text, join_token_id::text, key_fingerprint "
                       "FROM friends")
    assert len(rows) == 1
    pubkey, source, token, fingerprint = rows[0]
    assert pubkey == f"pending:{master}" and source == "master"
    assert token == master_node.MASTER_TOKEN_ID
    assert bytes(fingerprint).hex().upper() == chat_wire.key_fingerprint(MASTER.pub).upper()


def test_no_support_contact_once_removed_nor_on_the_master(conn, scratch_dsn, master):
    with conn.cursor() as cur:
        cur.execute("INSERT INTO user_settings (key, value) VALUES ('p2p.master_removed', 'true')")
    asyncio.run(_client(scratch_dsn)._ensure_master_contact())
    assert _rows(conn, "SELECT 1 FROM friends") == []
    with conn.cursor() as cur:
        cur.execute("DELETE FROM user_settings WHERE key = 'p2p.master_removed'")
    master_node.decide(MASTER.pub)
    asyncio.run(_client(scratch_dsn, MASTER)._ensure_master_contact())
    assert _rows(conn, "SELECT 1 FROM friends") == []


def test_the_backend_builds_one_client_where_it_owns_the_peer_surface(conn, scratch_dsn, master,
                                                                       monkeypatch):
    import p2p_chat
    from config import settings
    from urllib.parse import urlparse
    url = urlparse(scratch_dsn)
    for key, value in dict(postgres_host=url.hostname, postgres_port=url.port,
                           postgres_user=url.username, postgres_password=url.password,
                           postgres_db=url.path.lstrip("/")).items():
        monkeypatch.setattr(settings, key, value)
    monkeypatch.setattr(settings, "p2p_enabled", True)
    monkeypatch.setattr(p2p_chat, "_client_lock", asyncio.Lock())
    monkeypatch.setattr(p2p_chat, "_client_deps", {"announce_port": lambda: 8801})
    keys = {"who": ME}
    monkeypatch.setattr(p2p_chat, "_keys", lambda: (
        {"public_key_hex": keys["who"].pub}, keys["who"].key.private_bytes_raw(), ()))
    monkeypatch.setattr(p2p_chat, "client_identity", lambda: _ident(keys["who"]))

    async def started(self):
        self.running = True
    monkeypatch.setattr(cc.ChatClient, "start", started)

    async def scene(port, who):
        monkeypatch.setattr(settings, "p2p_sync_port", port)
        keys["who"] = who
        master_node.decide(who.pub)
        client = await p2p_chat.start_client()
        again = await p2p_chat.start_client()
        await p2p_chat.stop_client()
        return client, again

    assert asyncio.run(scene(0, ME)) == (None, None)            # launcher mode: the launcher's client
    assert asyncio.run(scene(8801, MASTER)) == (None, None)     # the master runs none
    client, again = asyncio.run(scene(8801, ME))
    assert client is not None and again is client
    # the master's stream connected: a seed import that waits for the network hears it
    import seed_import
    words = seed_import._words
    client._on_master_reachable(("192.0.2.1", 8801))
    assert seed_import._words == words + 1


class _Note(SimpleNamespace):
    pass


def test_the_one_listen_hands_a_reply_to_the_client_which_pushes_it_at_once(monkeypatch):
    import p2p_chat
    from routers import p2p as router
    pushed = []
    client = cc.ChatClient(SimpleNamespace(), identity=lambda: None, announce_port=lambda: 1)

    async def push_to(fid):
        pushed.append(fid)

    async def scene():
        client._loop, client._notify, client.running = asyncio.get_running_loop(), asyncio.Event(), True
        client._push_to = push_to
        monkeypatch.setattr(p2p_chat, "_client", client)
        monkeypatch.setattr("routers.peer_chat.ping_wake_by_friend_id", lambda fid: None)
        notes = [_Note(channel="sautium_chat", payload="msg:7:out"),
                 _Note(channel="sautium_chat", payload="msg:8:in")]
        await asyncio.to_thread(router._on_chat_notify, notes)     # the listener's thread
        for _ in range(50):
            if pushed:
                break
            await asyncio.sleep(0.01)
        return client._notify.is_set()

    assert asyncio.run(scene()) is True
    assert pushed == [7]


def _friend_of(conn, dsn, me, friend):
    return ChatService(dsn, me.key.private_bytes_raw(), me.pub).add_friend(
        public_key_hex=friend.pub, invite_code=friend.invite, username=friend.name)


def test_a_relayed_message_is_stored_and_receipted_and_a_warrant_collects_nothing(
        conn, scratch_dsn, master, caplog):
    _friend_of(conn, scratch_dsn, ME, FRIEND)
    client = _client(scratch_dsn)
    receipts = []

    async def receipt(envelope, relay_pubkey, ip, port):
        receipts.append(envelope["message_uuid"])
    client._send_delivery_receipt = receipt
    sender = ChatService(scratch_dsn, FRIEND.key.private_bytes_raw(), FRIEND.pub)
    msg_uuid, sent = str(uuid.uuid4()), datetime.now(timezone.utc).isoformat()
    frame = {"type": "deliver", "envelope": {
        "from_public_key": FRIEND.pub, "message_uuid": msg_uuid, "timestamp": sent,
        "encrypted": sender.encrypt_envelope("through the relay", msg_uuid, sent, ME.pub)}}
    import json
    asyncio.run(client._handle_relay_frame(json.dumps(frame), None, RELAY.pub, "192.0.2.9", 1))
    assert _rows(conn, "SELECT content FROM p2p_messages WHERE message_uuid = %s",
                 (msg_uuid,)) == [("through the relay",)]
    assert receipts == [msg_uuid]
    from desktop.p2p import diag_protocol
    warrant = json.dumps({"type": diag_protocol.FRAME_TYPE, "warrant": {"id": "w"}})
    with caplog.at_level("INFO", logger="desktop.p2p.chat_client"):
        asyncio.run(client._handle_relay_frame(warrant, None, MASTER.pub, "192.0.2.9", 1))
    assert "answers no warrant" in caplog.text and receipts == [msg_uuid]


class _Answer:
    def __init__(self, status, body):
        self.status, self._body = status, body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Session:
    def __init__(self, answer):
        self.answer = answer

    def post(self, url, json=None, ssl=None, allow_redirects=True):
        return self.answer(json)


def test_a_relay_counts_as_delivery_only_with_the_recipients_receipt(conn, scratch_dsn, monkeypatch):
    fid = _friend_of(conn, scratch_dsn, ME, FRIEND)
    client = _client(scratch_dsn)
    msg = client.store.prepare_outgoing(fid, "hello")
    row = _rows(conn, "SELECT id, content, timestamp, message_uuid::text FROM p2p_messages")[0]
    message = {"id": row[0], "content": row[1], "timestamp": row[2], "message_uuid": row[3]}
    assert msg["message_uuid"] == row[3]

    async def read_json(resp, cap):
        return resp._body
    monkeypatch.setattr(cc.wire, "read_json", read_json)

    def receipt_by(signer):
        def answer(body):
            ct_hash = hashlib.sha256(body["envelope"]["encrypted"].encode()).hexdigest()
            sig = signer.key.sign(chat_wire.delivery_payload(row[3], ct_hash).encode()).hex()
            return _Answer(200, {"delivered": True, "ack": {
                "public_key_hex": FRIEND.pub, "message_uuid": row[3],
                "ciphertext_sha256": ct_hash, "signature": sig}})
        return answer

    forged = asyncio.run(client._forward_via_relay(
        _Session(receipt_by(RELAY)), RELAY.pub, [("192.0.2.9", 1)], None, fid, FRIEND.pub,
        [message], _ident(ME)))
    assert forged is False and _rows(conn, "SELECT delivered FROM p2p_messages") == [(False,)]
    real = asyncio.run(client._forward_via_relay(
        _Session(receipt_by(FRIEND)), RELAY.pub, [("192.0.2.9", 1)], None, fid, FRIEND.pub,
        [message], _ident(ME)))
    assert real is True and _rows(conn, "SELECT delivered FROM p2p_messages") == [(True,)]


@pytest.mark.parametrize("verdict, heuristic, status", [
    (True, None, "reachable"), (False, None, "unreachable"),
    (False, ("cgnat", "router WAN 100.64.0.1 is private/carrier-grade"), "cgnat"),
    (None, None, "unknown")])
def test_the_verdict_is_recorded_and_its_consumers_follow_it(conn, scratch_dsn, monkeypatch,
                                                             verdict, heuristic, status):
    heard, dialled = [], []

    async def consumers(s, detail, port):
        heard.append((s, port))
    client = _client(scratch_dsn, heuristic=lambda: heuristic, on_reachability=consumers)

    async def probe(port):
        dialled.append(port)
        client.running = False                                 # one cycle
        return cc._ProbeResult(verdict, "the master's word")
    client._probe_reachability_via_master = probe
    client._rest = _no_sleep
    asyncio.run(client._reachability_loop())
    # the verdict is the verdict at the port the probe dialled (B-441)
    assert dialled == [8801] and heard == [(status, 8801)] and client.reachability == status
    assert client.reachable_at(8801) is (status == "reachable") and client.reachable_at(28801) is False
    assert _rows(conn, "SELECT value FROM user_settings WHERE key = %s",
                 ("p2p.reachability",)) == [(status,)]


async def _no_sleep(_s):
    return None


class _Vantages:
    """aiohttp.ClientSession for the probe: which addresses were asked, and
    one answer for all of them."""

    def __init__(self, answer=None):
        self.asked, self.answer = [], answer

    def __call__(self, **_kw):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return False

    def post(self, url, json=None, allow_redirects=True):
        self.asked.append(url)
        return _Answer(200, self.answer)


def _prober(scratch_dsn, monkeypatch, master_at, own, answer=None, hint=None):
    """A client whose master contact is known at `master_at`, with `own` as
    this node's public addresses; the vantages asked are recorded. The
    addresses are well-known public ones (a documentation range is not
    globally routable, so it is no vantage), and none is dialled."""
    import aiohttp
    from desktop.p2p import master_hint
    client = _client(scratch_dsn, own_addresses=lambda: frozenset(own))

    async def contact():
        return {"id": 1, "public_key_hex": MASTER.pub}

    async def peers(_friend, **_kw):
        return list(master_at)

    async def alive(*_a):
        return None

    async def read_json(resp, _cap):
        return resp._body
    client.master_contact, client.find_friend_peers, client._note_peer_alive = contact, peers, alive
    vantages = _Vantages(answer)
    monkeypatch.setattr(aiohttp, "ClientSession", vantages)
    monkeypatch.setattr(cc.wire, "read_json", read_json)
    monkeypatch.setattr(master_hint, "fetch", lambda: hint)
    return client, vantages


def test_a_vantage_behind_this_nodes_own_router_is_not_asked(scratch_dsn, master, monkeypatch):
    """The master at this node's own public address would dial its own
    forward of the port and answer `false` for a node whose mapping works
    (PI-NODE-2B §8.3): it is no vantage, and the verdict stays unknown."""
    client, vantages = _prober(scratch_dsn, monkeypatch, [("8.8.8.8", 8801)], {"8.8.8.8"},
                               answer={"reachable": False, "error": "ConnectError"})
    probe = asyncio.run(client._probe_reachability_via_master(8801))
    assert vantages.asked == []
    assert probe == cc._ProbeResult(None, cc.SAME_ROUTER_DETAIL, False)
    # ... and so for the Worker's hint, when the master is known by the LAN alone
    client, vantages = _prober(scratch_dsn, monkeypatch, [("192.168.7.9", 8801)], {"8.8.8.8"},
                               hint=("8.8.8.8", 8801))
    assert asyncio.run(client._probe_reachability_via_master(8801)).detail == cc.SAME_ROUTER_DETAIL
    assert vantages.asked == []


def test_a_vantage_elsewhere_is_asked_as_before(scratch_dsn, master, monkeypatch):
    client, vantages = _prober(scratch_dsn, monkeypatch, [("9.9.9.9", 8801)], {"8.8.8.8"},
                               answer={"reachable": False, "error": "ConnectError",
                                       "observed_ip": "8.8.8.8"})
    probe = asyncio.run(client._probe_reachability_via_master(8801))
    assert vantages.asked == ["https://9.9.9.9:8801/api/relay/probe-connect"]
    assert probe.verdict is False
    # with no router to ask (no UPnP, no DHT yet) nothing is left out
    client, vantages = _prober(scratch_dsn, monkeypatch, [("8.8.8.8", 8801)], set(),
                               answer={"reachable": True})
    assert asyncio.run(client._probe_reachability_via_master(8801)).verdict is True


def test_a_vantage_that_found_itself_behind_our_router_gives_no_verdict(scratch_dsn, master, monkeypatch):
    """A node that knows no public address of its own asks; the vantage
    that met its own key on the call-back says so, and the detail names it."""
    client, vantages = _prober(scratch_dsn, monkeypatch, [("8.8.8.8", 8801)], set(),
                               answer={"reachable": None, "same_router": True,
                                       "error": "the address is this node's own"})
    probe = asyncio.run(client._probe_reachability_via_master(8801))
    assert len(vantages.asked) == 1
    assert probe == cc._ProbeResult(None, cc.SAME_ROUTER_DETAIL, False)


def _asked_at(client, vantages, monkeypatch, scene) -> list:
    """The instants the client's own verdict loop asked the master at, while
    `scene(client)` ran on its loop."""
    asked, post = [], vantages.post

    def noted(url, **kw):
        asked.append(time.monotonic())
        return post(url, **kw)
    monkeypatch.setattr(vantages, "post", noted)

    async def run():
        client._loop = asyncio.get_running_loop()
        client._recheck, client._relay_need = asyncio.Event(), asyncio.Event()
        loop = asyncio.create_task(client._reachability_loop())
        await scene(client)
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)
    asyncio.run(run())
    return asked


@pytest.mark.parametrize("status, answer", [
    (200, {"reachable": True}), (200, {"reachable": False}),
    (200, {"reachable": None, "same_router": True}), (429, {"error": "probe cooldown"}), (503, {})])
def test_whatever_flaps_asks_the_master_once_a_cooldown(scratch_dsn, master, monkeypatch, status, answer):
    """The master answers these questions for every node (B-630): an address
    two lines share, a mapping that comes and goes ask it once in its own
    cooldown, whatever it answered."""
    cooldown = 0.3
    monkeypatch.setattr(cc.relay_admit, "PROBE_COOLDOWN", cooldown)
    client, vantages = _prober(scratch_dsn, monkeypatch, [("9.9.9.9", 8801)], set(), answer=answer)
    monkeypatch.setattr(vantages, "post", lambda url, **kw: _Answer(status, answer))
    flapped = []

    async def flaps(client):
        until = time.monotonic() + 1.0
        while time.monotonic() < until:
            client.recheck_reachability()
            flapped.append(1)
            await asyncio.sleep(0.005)
        await asyncio.sleep(2 * cooldown)
    asked = _asked_at(client, vantages, monkeypatch, flaps)
    gaps = [b - a for a, b in zip(asked, asked[1:])]
    assert len(flapped) > 10 and 3 <= len(asked) <= 5
    assert min(gaps) >= cooldown - 0.01, gaps


def test_a_recheck_within_the_cooldown_is_asked_at_its_end(scratch_dsn, master, monkeypatch):
    """A mapping made just after a probe: its verdict is a minute away, not
    the settled cadence's six hours."""
    cooldown = 0.4
    monkeypatch.setattr(cc.relay_admit, "PROBE_COOLDOWN", cooldown)
    client, vantages = _prober(scratch_dsn, monkeypatch, [("9.9.9.9", 8801)], set(), answer={"reachable": True})

    async def once_after_the_answer(client):
        client.recheck_reachability()
        await asyncio.sleep(0.15)
        client.recheck_reachability()
        await asyncio.sleep(2 * cooldown)
    asked = _asked_at(client, vantages, monkeypatch, once_after_the_answer)
    assert len(asked) == 2 and asked[1] - asked[0] >= cooldown - 0.01


def test_a_recheck_past_the_cooldown_and_one_nobody_answered_are_asked_at_once(scratch_dsn, master, monkeypatch):
    monkeypatch.setattr(cc.relay_admit, "PROBE_COOLDOWN", 0.3)
    client, vantages = _prober(scratch_dsn, monkeypatch, [("9.9.9.9", 8801)], set(), answer={"reachable": True})
    wanted = []

    async def two_words(client):
        for _ in range(2):
            wanted.append(time.monotonic())
            client.recheck_reachability()
            await asyncio.sleep(0.45)
    asked = _asked_at(client, vantages, monkeypatch, two_words)
    assert len(asked) == 2 and all(0 <= at - want < 0.25 for at, want in zip(asked, wanted))

    monkeypatch.setattr(cc.relay_admit, "PROBE_COOLDOWN", 60)
    client, vantages = _prober(scratch_dsn, monkeypatch, [("9.9.9.9", 8801)], set())

    def away(url, **_kw):
        raise OSError("no route")
    monkeypatch.setattr(vantages, "post", away)
    asked = _asked_at(client, vantages, monkeypatch, two_words)
    assert len(asked) == 2                                    # the network came back within the minute


def test_a_routers_word_stands_against_the_dhts():
    """One rule for whose word counts: the DHT's peers are strangers whose
    votes can be forged, so they are heard only where no router names an
    internet address — none at all, one behind another router, one whose WAN
    is down."""
    dht = SimpleNamespace(seen_addresses=frozenset({"9.9.9.9"}))
    assert cc.public_addresses(SimpleNamespace(external_ip="8.8.8.8"), dht) == {"8.8.8.8"}
    for silent in (None, *(SimpleNamespace(external_ip=ip) for ip in (None, "192.168.1.1", "100.64.0.9", "0.0.0.0"))):
        assert cc.public_addresses(silent, dht) == {"9.9.9.9"}
        assert cc.public_addresses(silent) == cc.public_addresses(silent, None) == frozenset()
        assert cc.public_addresses(silent, SimpleNamespace(seen_addresses=frozenset())) == frozenset()
    assert cc.public_addresses(SimpleNamespace(external_ip="2A00:1450:4001:0::1"), dht) == {"2a00:1450:4001::1"}


@pytest.mark.parametrize("router", ["8.8.8.8", None])
def test_votes_forged_to_name_the_master_leave_it_asked_and_the_verdict_its_own(
        conn, scratch_dsn, master, monkeypatch, router):
    """The asker's side of a forged vote: with the DHT's word heard here, an
    address of the master's took the master for a neighbour behind this node's
    router. It was not asked, and the tell that compared the two addresses
    called the node "cgnat": 60 packets, and a reachable node was off."""
    monkeypatch.chdir(REPO / "backend")              # main mounts static/ from its folder
    import main
    monkeypatch.setattr(main, "_upnp", SimpleNamespace(external_ip=router))
    monkeypatch.setattr(main, "_dht_service", SimpleNamespace(seen_addresses=frozenset({"9.9.9.9"})))
    client, vantages = _prober(scratch_dsn, monkeypatch, [("9.9.9.9", 8801)], main._router_address(),
                               answer={"reachable": True})
    client._heuristic = main._upnp_heuristic

    async def one_look(client):
        client.recheck_reachability()
        await asyncio.sleep(0.3)
    assert len(_asked_at(client, vantages, monkeypatch, one_look)) == 1
    assert client.reachable_at(8801)
    # ... and with the master away it is a node not yet checked, which announces, never "cgnat"
    client, vantages = _prober(scratch_dsn, monkeypatch, [("9.9.9.9", 8801)], main._router_address())
    client._heuristic = main._upnp_heuristic

    def away(url, **_kw):
        raise OSError("no route")
    monkeypatch.setattr(vantages, "post", away)
    _asked_at(client, vantages, monkeypatch, one_look)
    assert client.reachability == "unknown" and not client._needs_relay()


def test_both_runtimes_ask_by_their_routers_word_and_answer_by_the_one_rule():
    import inspect
    from desktop.p2p import p2p_manager
    launcher = inspect.getsource(p2p_manager.P2PManager.start)
    assert "own_addresses=lambda: public_addresses(self._upnp)," in launcher
    assert "own_addresses = lambda: public_addresses(self._upnp, self._dht_service)" in launcher
    docker = (REPO / "backend" / "main.py").read_text(encoding="utf-8")
    assert "own_addresses=_router_address," in docker and "set_own_addresses(_own_addresses)" in docker


@pytest.mark.parametrize("wan, tell", [
    ("8.8.8.8", None), (None, None), ("10.0.0.7", "cgnat"), ("100.64.0.9", "cgnat")])
def test_a_router_behind_another_is_told_by_its_own_address(wan, tell):
    said = cc.upnp_heuristic(SimpleNamespace(external_ip=wan))
    assert (said and said[0]) == tell and cc.upnp_heuristic(None) is None


def test_a_docker_nodes_relay_role_and_own_announces_follow_the_verdict(monkeypatch):
    """Each at the port it names (B-441): the DHT's gate holds the verdict
    and its port, the relay role asks `_relays()` — reachable at the port
    peers dial — and the DHT holds relay only then."""
    monkeypatch.chdir(REPO / "backend")              # main mounts static/ from its folder
    import main
    import p2p_chat
    from routers import peer_chat
    calls = []
    dht = SimpleNamespace(set_verdict=lambda status, port: calls.append(("verdict", status, port)),
                          network_answers=lambda: calls.append(("filled",)))

    async def hold_offer(offer):
        calls.append(("held", sorted(offer)))
    dht.hold_offer = hold_offer

    async def offer():
        return ["relay", "sync"]
    client = cc.ChatClient(SimpleNamespace(), identity=lambda: None, announce_port=main._announce_port)
    monkeypatch.setattr(p2p_chat, "_client", client)
    monkeypatch.setattr(main, "_dht_service", dht)
    monkeypatch.setattr(main, "_upnp", None)
    monkeypatch.setattr(main, "_offer", offer)
    monkeypatch.setattr(main.settings, "p2p_sync_port", 8801)
    monkeypatch.setattr(main.settings, "p2p_announce_port", 0)
    monkeypatch.setattr(peer_chat, "relay_has_room", lambda: True)
    monkeypatch.setattr(peer_chat, "close_relay_clients", lambda: calls.append(("close",)))

    def verdict(status, port):
        client.reachability, client.verdict_port = status, port
        asyncio.run(main._apply_reachability(status, "", port))
        out = list(calls)
        calls.clear()
        return out
    assert verdict("reachable", 8801) == [("verdict", "reachable", 8801), ("filled",),
                                            ("held", ["relay", "sync"])]
    assert verdict("unreachable", 8801) == [("verdict", "unreachable", 8801), ("close",), ("held", ["sync"])]
    assert verdict("unknown", None) == [("verdict", "unknown", None), ("close",), ("held", ["sync"])]
    # reachable, but at a port this node no longer names: no relay role
    assert verdict("reachable", 28801) == [("verdict", "reachable", 28801), ("filled",), ("close",),
                                             ("held", ["sync"])]


def test_an_internet_vantage_proves_reachability_and_the_bridge_gateway_does_not(monkeypatch):
    import p2p_app
    import p2p_chat
    noted = []
    monkeypatch.setattr(p2p_chat, "_client", SimpleNamespace(note_inbound_reachable=noted.append))
    for addr in ("172.17.0.1", "10.9.8.7", "127.0.0.1", None):
        p2p_app._note_inbound(addr, "203.0.113.7:8801")
    assert noted == []
    p2p_app._note_inbound("8.8.4.4", "203.0.113.7:8801")   # a global address (TEST-NET is not one)
    p2p_app._note_inbound("8.8.4.4", "203.0.113.7")         # its Host names no port
    assert noted == [8801, None]


def test_a_message_kept_past_the_mailboxs_keep_is_waiting_again(conn, scratch_dsn):
    fid = _friend_of(conn, scratch_dsn, ME, FRIEND)
    store = ChatService(scratch_dsn, ME.key.private_bytes_raw(), ME.pub)
    store.prepare_outgoing(fid, "kept a while")
    with conn.cursor() as cur:
        cur.execute("UPDATE p2p_messages SET parked_at = now() - %s * interval '1 second'",
                    (chat_wire.MAILBOX_TTL_S + 60,))
    (row,) = store.get_pending_messages()
    assert row["parked_at"] is None                  # gone from the mailbox: deposited again
    store.mark_parked(row["id"])
    (row,) = store.get_pending_messages()
    assert row["parked_at"] is not None              # kept again, from now


def test_a_frame_that_raises_is_counted_against_its_relay_and_its_stream_goes_on(monkeypatch, scratch_dsn):
    """A database that is away is no word on the frame: the stream ends, and
    it comes again."""
    import aiohttp

    class Content:
        def __aiter__(self):
            async def lines():
                for i in range(6 * cc.RELAY_REFUSALS_PER_WINDOW):
                    yield b"data: %d\n" % i
            return lines()

    class Resp:
        status, headers, content = 200, {}, Content()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class Session:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def get(self, url, headers=None, allow_redirects=True):
            return Resp()
    monkeypatch.setattr(aiohttp, "ClientSession", Session)
    monkeypatch.setattr(aiohttp, "TCPConnector", lambda **k: None)
    monkeypatch.setattr(cc, "pinned_ssl_context", lambda *a: None)
    client = _client(scratch_dsn)
    assert asyncio.run(client._vouch(RELAY.pub, "take", ("192.0.2.9", 1))) is not None
    met, raised = [], [UnicodeError("label empty")]

    async def frame(data, relay, relay_pubkey, ip, port):
        met.append(int(data))
        if data.strip() == "2":
            return None
        raise raised[0]
    client._handle_relay_frame = frame

    async def resolve():
        return None, ("192.0.2.9", 1)
    asyncio.run(asyncio.wait_for(client._relay_subscription_loop(RELAY.pub, resolve, False), 20))
    # One past what a relay may have refused, the honest frame between them read
    assert met == list(range(cc.RELAY_REFUSALS_PER_WINDOW + 2))
    assert client._relay_refused_until[RELAY.pub] > time.time()

    client._relay_refused_until.clear()
    met.clear()
    raised[0] = psycopg2.OperationalError("the database system is shutting down")

    async def no_more(_seconds):
        client.running = False
    real = asyncio.sleep
    monkeypatch.setattr(cc.asyncio, "sleep", lambda s: real(0) if s == 0 else no_more(s))
    assert asyncio.run(client._vouch(RELAY.pub, "take", ("192.0.2.9", 1))) is not None
    asyncio.run(asyncio.wait_for(client._relay_subscription_loop(RELAY.pub, resolve, False), 20))
    assert met == [0] and client._relay_refused_until == {}


def test_a_peer_relay_that_sends_more_than_a_relay_does_is_let_go(monkeypatch, scratch_dsn):
    """A stranger recruited as a peer relay streams frames without end: the
    client lets it go past its budget, and asks it again only in an hour."""
    from collections import deque
    frames, refusals = deque(), deque()
    assert not any(cc.ChatClient._over_budget(frames, refusals, None)
                   for _ in range(cc.RELAY_FRAMES_PER_WINDOW))
    assert cc.ChatClient._over_budget(frames, refusals, None)
    frames, refusals = deque(), deque()
    assert not any(cc.ChatClient._over_budget(frames, refusals, "rejected")
                   for _ in range(cc.RELAY_REFUSALS_PER_WINDOW))
    assert cc.ChatClient._over_budget(frames, refusals, "duplicate")

    import aiohttp

    class Content:
        def __aiter__(self):
            async def lines():
                for _ in range(10_000):
                    yield b"data: {}\n"
            return lines()

    class Resp:
        status, headers, content = 200, {}, Content()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class Session:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def get(self, url, headers=None, allow_redirects=True):
            return Resp()
    monkeypatch.setattr(aiohttp, "ClientSession", Session)
    monkeypatch.setattr(aiohttp, "TCPConnector", lambda **k: None)
    monkeypatch.setattr(cc, "pinned_ssl_context", lambda *a: None)
    client = _client(scratch_dsn)
    assert asyncio.run(client._vouch(RELAY.pub, "take", ("192.0.2.9", 1))) is not None  # the recruiter's
    handled = []

    async def frame(*a):
        handled.append(1)
    client._handle_relay_frame = frame

    async def resolve():
        return None, ("192.0.2.9", 1)
    asyncio.run(asyncio.wait_for(client._relay_subscription_loop(RELAY.pub, resolve, is_master=False), 10))
    assert len(handled) == cc.RELAY_FRAMES_PER_WINDOW + 1
    assert client._relay_refused_until[RELAY.pub] > time.time() + 3000


def test_a_beacon_names_a_handful_of_siblings_at_most():
    from desktop.p2p import lan_discovery
    import json
    lan = lan_discovery.LANDiscovery(sync_port=1, node_id="me")
    beacon = json.dumps({"sautium": lan_discovery.PROTOCOL_VERSION, "node_id": "other", "sync_port": 24001,
                         "nodes": list(range(30000, 30150))}).encode()
    parsed = lan._parse_beacon(beacon, "192.0.2.9")
    assert parsed is not None and len(parsed[2]["nodes"]) == lan_discovery.MAX_SIBLINGS


def test_a_frame_from_the_master_pulls_and_then_pushes_what_is_still_kept(monkeypatch, master):
    client = cc.ChatClient(SimpleNamespace(), identity=lambda: _ident(ME), announce_port=lambda: 1)
    calls = []

    async def pull(friend, peers):
        calls.append("pull")

    async def push(friend, ip, port):
        calls.append("push")
    client._sync_chat_history, client._push_master_outbox = pull, push
    row = {"id": 1, "public_key_hex": MASTER.pub}
    assert asyncio.run(client._handle_relay_frame('{"type": "message"}', row, MASTER.pub,
                                                  "192.0.2.9", 1)) is None
    assert calls == ["pull", "push"]
    calls.clear()
    asyncio.run(client._handle_relay_frame('{"type": "message"}', {"id": 2}, FRIEND.pub, "192.0.2.9", 1))
    assert calls == ["pull"]                          # another friend's relay: its history only


def test_a_mapping_of_the_peer_port_asks_the_verdict_again(monkeypatch):
    monkeypatch.chdir(REPO / "backend")
    import main
    import p2p_chat
    rechecks, ports = [], []
    monkeypatch.setattr(p2p_chat, "_client", SimpleNamespace(recheck_reachability=lambda: rechecks.append(1)))
    monkeypatch.setattr(main, "_dht_service", SimpleNamespace(set_announce_port=ports.append))
    ready = asyncio.Event
    upnp = SimpleNamespace(is_available=True, will_keep=lambda: None, open_ports=lambda: "198.51.100.1",
                           get_external_port=lambda p: 28801)

    async def keep(port, on_external, on_followed):
        on_external(28802)                            # the router rebooted, a new external port
    upnp.keep_mapped = keep
    monkeypatch.setattr(main, "_upnp", upnp)
    monkeypatch.setattr(main.settings, "p2p_sync_port", 8801)

    async def scene():
        main._peer_ready = ready()
        main._peer_ready.set()
        await main._map_peer_port()
    asyncio.run(scene())
    assert ports == [28801, 28802] and rechecks == [1, 1]


def test_a_lost_mapping_announces_the_local_port_and_asks_the_verdict_again(monkeypatch):
    """A renewal the router refused (upnp_service.renew_ports): the external
    port is gone, so the DHT names the port the node listens on."""
    monkeypatch.chdir(REPO / "backend")
    import main
    import p2p_chat
    rechecks, ports = [], []
    monkeypatch.setattr(p2p_chat, "_client", SimpleNamespace(recheck_reachability=lambda: rechecks.append(1)))
    monkeypatch.setattr(main, "_dht_service", SimpleNamespace(set_announce_port=ports.append))
    upnp = SimpleNamespace(is_available=True, will_keep=lambda: None, open_ports=lambda: "198.51.100.1",
                           get_external_port=lambda p: 8802)

    async def keep(port, on_external, on_followed):
        on_external(None)
    upnp.keep_mapped = keep
    monkeypatch.setattr(main, "_upnp", upnp)
    monkeypatch.setattr(main.settings, "p2p_sync_port", 8801)
    monkeypatch.setattr(main.settings, "p2p_announce_port", 0)

    async def scene():
        main._peer_ready = asyncio.Event()
        main._peer_ready.set()
        await main._map_peer_port()
    asyncio.run(scene())
    assert ports == [8802, 8801] and rechecks == [1, 1]


def test_the_masters_stream_leaves_an_address_that_failed_to_connect_for_the_next(master):
    client = cc.ChatClient(SimpleNamespace(), identity=lambda: _ident(ME), announce_port=lambda: 1)
    client.running = True
    bad, good = ("10.9.8.7", 8801), ("198.51.100.4", 8801)
    held = {}

    async def setting(key):
        return None

    async def contact():
        return {"id": 1, "public_key_hex": MASTER.pub, "invite_code": master}

    async def peers(friend, refresh=False, untargeted=True):
        assert untargeted is False
        return [bad, good]

    async def subscribe(pubkey, resolve, is_master):
        held["resolve"] = resolve
    client.setting, client.master_contact, client.find_friend_peers = setting, contact, peers
    client._relay_subscription_loop = subscribe
    asyncio.run(client._master_wake_loop())
    resolve = held["resolve"]
    assert asyncio.run(resolve())[1] == bad               # the proven head first
    client._master_failed[bad] = time.time() + 600        # it failed the pin
    assert asyncio.run(resolve())[1] == good
    client._master_failed[good] = time.time() + 900       # both failed: the least lately
    assert asyncio.run(resolve())[1] == bad
