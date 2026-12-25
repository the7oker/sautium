"""The DHT's peers tell the node where they see it (DHT-SEEN-1, B-630), on
real alerts of a real libtorrent session.

The service heard none until 2026-12-25: libtorrent posts external_ip_alert in
a category it had not asked for, and the tests called its handler by hand. So
nothing here does. The session is the one DHTService makes, with its own
settings but for the address it listens on, this machine's loopback; the voters
are sockets on other loopback addresses, each of them one voter, and what they
say is the "ip" of a BEP 42 answer. Nothing leaves the machine."""

import asyncio
import inspect
import logging
import socket
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from desktop.p2p import chat_client, dht_service, relay_admit

lt = pytest.importorskip("libtorrent")

HOME, NEXT, THIRD = "45.77.1.2", "45.78.1.2", "45.79.1.2"       # where the voters see the node
TUNNEL, LIE = "146.70.1.9", "81.2.3.%d"
# An outcome turns at 50 votes counted. libtorrent remembers who voted in a
# filter of 128 bits, so some voters are taken for others and not counted
TURN = 120


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Peers:
    """Voters, each at an address of its own; a vote is counted once a voter."""

    def __init__(self, port: int):
        self.port, self.n = port, 0

    def say(self, address: str, votes: int = 1, at: str = "127.0.0.1") -> None:
        said = socket.inet_pton(socket.AF_INET6 if ":" in address else socket.AF_INET, address) + b"\x1a\xe1"
        packet = b"d2:ip%d:%s1:rd2:id20:%se1:t2:zz1:y1:re" % (len(said), said, b"v" * 20)
        for _ in range(votes):
            self.n += 1
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                try:
                    s.bind((f"127.{10 + self.n // 62500}.{self.n // 250 % 250}.{1 + self.n % 250}", 0))
                except OSError:
                    pytest.skip("this system has one loopback address: no voters")
                s.sendto(packet, (at, self.port))


@pytest.fixture
def scene(monkeypatch):
    """scene(play, ways=…) runs play(dht, peers, asked) on a started service
    that listens on `ways`; `asked` counts its seen-elsewhere word, and
    `dht.named` holds what libtorrent's alerts named."""
    def run(play, ways=("127.0.0.1",)):
        port = _free_port()
        real = lt.session_params
        fake = SimpleNamespace(**{name: getattr(lt, name) for name in dir(lt) if not name.startswith("__")})
        fake.session_params = lambda settings: real(
            {**settings, "listen_interfaces": ",".join(f"{way}:{port}" for way in ways)})
        monkeypatch.setattr(dht_service, "lt", fake)
        monkeypatch.setattr(dht_service, "DHT_ROUTERS", [("127.0.0.250", 9)])      # its way in: nobody
        dht = dht_service.DHTService(sharing_enabled=lambda: True, listen_port=port, http_port=8801)
        handle, dht.named = dht._handle_alert, []

        def noted(alert):
            if isinstance(alert, lt.external_ip_alert):
                dht.named.append(str(alert.external_address))
            handle(alert)
        monkeypatch.setattr(dht, "_handle_alert", noted)
        asked = []
        dht.set_seen_elsewhere_listener(lambda: asked.append(dht.seen_addresses))

        async def whole():
            await dht.start()
            await _until(dht._session.is_dht_running)
            try:
                await play(dht, Peers(port), asked)
            finally:
                await dht.stop()
        asyncio.run(whole())
    return run


async def _until(done, seconds=5.0):
    end = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < end, "not in time"
        await asyncio.sleep(0.02)


async def _read():
    """Past the service's next reading of the alerts."""
    await asyncio.sleep(1.1)


def test_the_address_its_peers_see_it_at_is_heard_and_a_move_asks_the_verdict(scene):
    """The hole itself: the service's own alert mask. The first sighting asks
    nothing, the outcome's change asks once, and a few voters are no outcome."""
    async def play(dht, peers, asked):
        assert dht.seen_addresses == frozenset()
        peers.say(HOME, 2)
        await _until(lambda: dht.seen_addresses == {HOME})
        assert chat_client.public_addresses(None, dht) == {HOME}
        peers.say(NEXT, 20)
        await _read()
        assert dht.seen_addresses == {HOME} and asked == []
        peers.say(NEXT, TURN)
        await _until(lambda: dht.seen_addresses == {NEXT})
        assert asked == [{NEXT}] and dht.named == [HOME, NEXT]
    scene(play)


def test_the_last_voters_word_is_not_taken_for_the_votes_outcome(scene, caplog):
    """libtorrent's alert names the address of the vote that turned the
    outcome. Here that is a stranger's nonsense: the node knows it moved, asks
    the verdict, and holds no address until a change is named rightly."""
    caplog.set_level(logging.INFO, "desktop.p2p.dht_service")

    async def play(dht, peers, asked):
        peers.say(HOME, 2)
        await _until(lambda: dht.seen_addresses == {HOME})
        peers.say(NEXT, 45)
        for n in range(20):
            peers.say(LIE % (n + 1))
        await _until(lambda: len(dht.named) == 2)
        assert dht.named[1].startswith("81.2.3.")           # a libtorrent that names the outcome needs no check
        assert dht.seen_addresses == frozenset() and asked == [frozenset()]
        assert "DHT: peers see this node at another address, not named now (it was 45.77.1.2)" in caplog.text
        peers.say(THIRD, TURN)
        await _until(lambda: dht.seen_addresses == {THIRD})
        assert asked == [frozenset(), {THIRD}]
    scene(play)


def test_a_first_voter_that_lies_is_put_right(scene):
    async def play(dht, peers, asked):
        peers.say(LIE % 1)
        await _until(lambda: dht.seen_addresses == {LIE % 1})
        peers.say(HOME, TURN)
        await _until(lambda: dht.seen_addresses == {HOME})
        assert asked == [{HOME}]
    scene(play)


@pytest.mark.parametrize("address", ["192.168.1.10", "10.0.0.5", "100.70.1.1", "127.0.0.1", "0.0.0.0", "2a01:4f8::1"])
def test_an_address_that_is_no_internet_ones_is_no_vote(scene, address):
    """libtorrent's own rule, relied on: a private address, and an IPv6 one
    from a voter that came over IPv4, count for nothing."""
    async def play(dht, peers, asked):
        peers.say(address, 5)
        await _read()
        assert dht.named == [] and dht.seen_addresses == frozenset()
    scene(play)


def test_an_address_nobody_can_hold_is_never_this_nodes_own(scene):
    async def play(dht, peers, asked):
        peers.say("240.0.0.7", 3)
        await _until(lambda: dht.seen_addresses == {"240.0.0.7"})
        assert chat_client.public_addresses(None, dht) == frozenset()
    scene(play)


def test_two_ways_out_are_two_addresses_and_neither_is_a_move(scene):
    """A tunnel beside the router: libtorrent holds a vote of its own for each
    address it listens on, and its alert does not say whose it is."""
    async def play(dht, peers, asked):
        peers.say(HOME, 2)
        peers.say(TUNNEL, 2, at="127.0.0.2")
        await _until(lambda: dht.seen_addresses == {HOME, TUNNEL})
        await _read()
        assert asked == []
        peers.say(NEXT, TURN)
        await _until(lambda: dht.seen_addresses == {NEXT, TUNNEL})
        assert asked == [{NEXT, TUNNEL}]
    scene(play, ways=("127.0.0.1", "127.0.0.2"))


def test_a_way_out_that_is_gone_takes_its_address_with_it(scene, monkeypatch):
    """libtorrent posts nothing as a tunnel goes; the keys' cycle reads its
    ids. An exit's address is shared by many, and no one there is behind this
    node's router any more."""
    monkeypatch.setattr(dht_service, "DHT_BOOTSTRAP_TIMEOUT", 0.2)      # nobody to fill a table from

    async def play(dht, peers, asked):
        peers.say(HOME, 2)
        peers.say(TUNNEL, 2, at="127.0.0.2")
        await _until(lambda: dht.seen_addresses == {HOME, TUNNEL})
        dht._session.apply_settings({"listen_interfaces": f"127.0.0.1:{peers.port}"})
        dht._announces_enabled = False                          # the cycle reads, whatever it announces
        cycle = asyncio.create_task(dht._reannounce_keys())
        end = time.monotonic() + 5
        while dht.seen_addresses != {HOME} and time.monotonic() < end:
            dht.reannounce_now()
            await asyncio.sleep(0.1)
        cycle.cancel()
        await asyncio.gather(cycle, return_exceptions=True)
        assert dht.seen_addresses == {HOME} and asked == []
    scene(play, ways=("127.0.0.1", "127.0.0.2"))


def test_two_changes_nobody_named_are_two_words(scene):
    async def play(dht, peers, asked):
        peers.say(HOME, 2)
        await _until(lambda: dht.seen_addresses == {HOME})
        for change, address in enumerate((NEXT, THIRD), 1):
            peers.say(address, 45)
            for n in range(20):
                peers.say(LIE % (20 * change + n))
            await _until(lambda: len(dht.named) == change + 1)
            assert len(asked) == change and dht.seen_addresses == frozenset()
    scene(play)


def test_a_change_whose_alert_was_dropped_is_heard_at_the_keys_cycle(scene, monkeypatch):
    """A full alert queue drops what comes next, this alert too."""
    async def play(dht, peers, asked):
        peers.say(HOME, 2)
        await _until(lambda: dht.seen_addresses == {HOME})
        monkeypatch.setattr(dht, "_handle_alert", lambda alert: None)
        peers.say(NEXT, TURN)
        await _read()
        assert dht.seen_addresses == {HOME} and asked == []
        dht._peers_see(None)
        assert dht.seen_addresses == frozenset() and asked == [frozenset()]
        dht._peers_see(None)
        assert asked == [frozenset()]
    scene(play)


def test_another_lan_address_is_a_first_sighting_and_the_old_ones_word_goes(scene):
    """The move is told by the address's own watch (_lan_moved): the vote at
    the new one begins anew, as libtorrent's does."""
    async def play(dht, peers, asked):
        peers.say(HOME, 2)
        await _until(lambda: dht.seen_addresses == {HOME})
        dht._session.apply_settings({"listen_interfaces": f"127.0.0.3:{peers.port}"})
        end = time.monotonic() + 5
        while dht.seen_addresses != {NEXT} and time.monotonic() < end:      # until its socket is open
            peers.say(NEXT, at="127.0.0.3")
            await asyncio.sleep(0.1)
        assert dht.seen_addresses == {NEXT} and asked == []
    scene(play)


def test_the_dht_begun_anew_in_the_session_keeps_what_it_was_told(scene):
    """DHTService._ask_the_way switches the DHT off and on when the network
    returns: the vote is the socket's and stays, and so does its word."""
    async def play(dht, peers, asked):
        peers.say(HOME, 2)
        await _until(lambda: dht.seen_addresses == {HOME})
        for on in (False, True):
            dht._session.apply_settings({"enable_dht": on})
        await _until(dht._session.is_dht_running)
        peers.say(HOME, TURN)
        await _read()
        assert dht.seen_addresses == {HOME} and asked == []
        peers.say(NEXT, TURN)
        await _until(lambda: dht.seen_addresses == {NEXT})
        assert asked == [{NEXT}]
    scene(play)


# -- the word's way to the master, on both runtimes ------------------------------------------

def _runtime(name, monkeypatch, client):
    """The runtime's own listener for the word, with `client` as its chat client."""
    if name == "launcher":
        from desktop.p2p import p2p_manager
        assert "set_seen_elsewhere_listener(self._seen_elsewhere)" in inspect.getsource(p2p_manager.P2PManager.start)
        manager = p2p_manager.P2PManager.__new__(p2p_manager.P2PManager)
        manager._chat_client = client
        return manager._seen_elsewhere
    backend = Path(__file__).resolve().parents[2] / "backend"
    if str(backend) not in sys.path:
        sys.path.insert(0, str(backend))
    monkeypatch.chdir(backend)                          # main mounts static/ relative to its directory
    import main
    import p2p_chat
    monkeypatch.setattr(p2p_chat, "_client", client)
    assert "set_seen_elsewhere_listener(_seen_elsewhere)" in inspect.getsource(main)
    return main._seen_elsewhere


def _client(monkeypatch, asked):
    """A chat client whose master is an answer: `asked` has the instant of
    each question that would reach it."""
    import aiohttp
    from desktop.p2p import master_node
    ident = SimpleNamespace(public_key_hex="ab" * 32, sign=lambda message: b"sig")
    client = chat_client.ChatClient(SimpleNamespace(), identity=lambda: ident, announce_port=lambda: 8801)

    class Master:
        def __init__(self, **_kw):
            self.status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        def post(self, url, **_kw):
            asked.append(time.monotonic())
            return self

    async def answer(*_a, **_kw):
        return {"id": 1, "public_key_hex": master_node.MASTER_PUBKEY_HEX, "reachable": True}

    async def peers(*_a, **_kw):
        return [("9.9.9.9", 8801)]

    async def nothing(*_a, **_kw):
        return None
    monkeypatch.setattr(aiohttp, "ClientSession", Master)
    monkeypatch.setattr(chat_client.wire, "read_json", answer)
    monkeypatch.setattr(master_node, "master_configured", lambda: True)
    client.master_contact, client.find_friend_peers = answer, peers
    client._note_peer_alive = client._write_settings = nothing
    return client


@pytest.mark.parametrize("runtime", ["launcher", "docker"])
def test_an_address_that_flaps_asks_the_master_once_a_cooldown(scene, monkeypatch, runtime):
    """The master answers this question for every node. Two outside addresses
    that take turns, ten times over: each turn is a word, and the words of one
    cooldown are one question (ChatClient._rest). Nor do they reach further:
    the relay need and the verdict's consumers hear the probe's verdicts, not
    the words (anybody can forge the votes)."""
    cooldown, questions = 1.5, []
    monkeypatch.setattr(relay_admit, "PROBE_COOLDOWN", cooldown)
    client = _client(monkeypatch, questions)
    listener = _runtime(runtime, monkeypatch, client)

    async def play(dht, peers, asked):
        told, recruits, verdicts = [], [], []
        dht.set_seen_elsewhere_listener(lambda: (told.append(1), listener()))
        client.running, client._loop = True, asyncio.get_running_loop()
        client._recheck, client._relay_need = asyncio.Event(), SimpleNamespace(set=lambda: recruits.append(1))

        async def consumer(*verdict):
            verdicts.append(verdict)
        client._on_reachability = consumer
        loop = asyncio.create_task(client._reachability_loop())
        peers.say(HOME, 2)
        await _until(lambda: dht.seen_addresses == {HOME})
        started = time.monotonic()
        for turn in range(10):
            where = (NEXT, HOME)[turn % 2]
            peers.say(where, TURN)
            await _until(lambda: dht.seen_addresses == {where})
        took = time.monotonic() - started
        await asyncio.sleep(cooldown + 0.3)
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)
        assert len(told) == 10
        assert 2 <= len(questions) <= took / cooldown + 2
        assert len(recruits) == 1 and len(verdicts) <= len(questions)       # unknown to reachable, once
        assert min(b - a for a, b in zip(questions, questions[1:])) >= cooldown - 0.01
        assert client.reachable_at(8801)
    scene(play)
