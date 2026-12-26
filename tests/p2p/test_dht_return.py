"""A node that starts before its network, or whose address goes and comes
back, finds its peers once the network is there (DHT-RETURN-1, B-627).

libtorrent asks the way into the DHT once: the routers' names as a session
starts, a restored table's nodes as its DHT begins, and neither for the DHT
node of an address it opens later. A session begun with no network stood with
an empty table for good, and so did a running one whose address went away
(measured on a closed network of 120 sessions, 2026-12-24). The words that the
network is there — the address held anew, the master's stream connected — fill
the table now (DHTService.network_answers), and what the start did without
the network gets its due, once.

The session here is the test's own and keeps the rules above, read off
libtorrent's source and seen in that measurement; what the service hands to a
real one, with no network at all, is the last tests' question. Nothing here
reaches the public DHT: the routers' names are answered by the test."""

import asyncio
import inspect
import socket
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from desktop.p2p import dht_service

NODES = [("198.18.%d.1" % i, 6881) for i in range(1, 101)]
NODE_KEY, USER_KEY = dht_service.node_infohash(), dht_service.user_infohash("someone#X")


def _table(nodes) -> bytes:
    return b"".join(socket.inet_aton(ip) + port.to_bytes(2, "big") for ip, port in nodes)


class Net:
    """What the machine's network does: an address held, names, a line.
    `silent`: the names nobody answers, their askers held until `release`.
    `still`: the asker of now is through, or stands at a silent name."""

    def __init__(self, address=True, names=True, line=True, slow=False, silent=()):
        self.address, self.names, self.line, self.slow, self.silent = address, names, line, slow, set(silent)
        self.asked, self.release, self.still = [], threading.Event(), None
        self.unheard_move = False                          # an address moved, and libtorrent has not heard it

    def lookup(self, host, port, *_a, **_kw):
        self.asked.append(host)
        if host in self.silent:
            self.still.set()
            self.release.wait(10)
        if not (self.address and self.names):
            raise socket.gaierror(-3, "Temporary failure in name resolution")
        ip = f"198.18.200.{[h for h, _ in dht_service.DHT_ROUTERS].index(host) + 1}"
        return [(socket.AF_INET, socket.SOCK_DGRAM, 17, "", (ip, port))]


class Session:
    """libtorrent's session as far as its DHT's way in goes (2.1.3's
    session_impl: start_dht, reopen_listen_sockets, on_dht_router_name_lookup)."""

    def __init__(self, net, params):
        self.net, self.settings, self.state = net, params.settings, params.dht_state
        self.routers, self.queued, self.table = [], [], 0
        self.on, self.begun, self.seeds, self.fed, self.announced = False, 0, [], [], []

    def apply_settings(self, settings):
        self.table, self.on = 0, settings["enable_dht"]
        if self.on:
            self.begun += 1
            self.seeds, self.state, self.queued = self.routers + self.queued + (self.state or []), None, []
            if self.seeds and self.net.address and self.net.line:
                self.table = 1 if self.net.slow else 80

    def add_dht_router(self, host, port):
        self.routers.append((host, port))

    def add_dht_node(self, node):
        (self.fed if self.on else self.queued).append(node)

    def is_dht_running(self):
        return self.on

    def reopen_network_sockets(self, flags):
        assert flags == 0
        if self.net.unheard_move:
            self.table, self.net.unheard_move = 0, False

    def status(self):
        return SimpleNamespace(dht_nodes=self.table)

    def dht_announce(self, key, port, flags):
        self.announced.append((key, self.table))

    def session_state(self, flags):
        return _table(NODES[:self.table])

    def pop_alerts(self):
        return []

    def pause(self):
        pass

    def heard(self, key):
        """How many announces of `key` met a table with somebody in it."""
        return sum(1 for k, table in self.announced if k == key and table)


class Store:
    def __init__(self, state=None):
        self.state, self.saves = state, []

    def load(self):
        return self.state

    def save(self, buf):
        self.saves.append(bytes(buf))

    def close(self):
        pass


@pytest.fixture
def lab(monkeypatch):
    """(net, store) -> a service on them, the node's keys at no spacing, its
    window 0.2 s, and the session it makes."""
    def make(net, store=None):
        class Thread(threading.Thread):
            """The one that asks the routers' names: what the network
            answers at once is there before the loop goes on, and the loop's
            clock stood meanwhile — however late the host runs the thread,
            the windows are spent on a silent name alone."""

            def start(self):
                if self.name != "dht-router-names":
                    return super().start()
                loop = asyncio.get_running_loop()
                clock, began = loop.time, loop.time()
                self.still = net.still = threading.Event()
                super().start()
                assert self.still.wait(10)
                stood = clock() - began
                loop.time = lambda: clock() - stood

            def run(self):
                try:
                    super().run()
                finally:
                    if self.name == "dht-router-names":
                        self.still.set()
        monkeypatch.setattr(dht_service, "threading", SimpleNamespace(Thread=Thread))
        monkeypatch.setattr(dht_service, "lt", SimpleNamespace(
            session_params=lambda settings: SimpleNamespace(settings=settings, dht_state=None),
            read_session_params=lambda buf: SimpleNamespace(dht_state=_nodes(buf)),
            session=lambda params: Session(net, params),
            bdecode=lambda buf: {b"dht state": {b"nodes": [buf[i:i + 6] for i in range(0, len(buf), 6)]}},
            write_session_params_buf=lambda state: state,
            save_state_flags_t=SimpleNamespace(save_dht_state=1), sha1_hash=bytes,
            alert=SimpleNamespace(category_t=SimpleNamespace(dht_notification=1, dht_operation_notification=2,
                                                             status_notification=4)),
        ), raising=False)
        monkeypatch.setattr(dht_service, "HAS_LIBTORRENT", True)
        monkeypatch.setattr(dht_service, "MIN_ANNOUNCE_SPACING", 0.0)
        for name, seconds in (("DHT_BOOTSTRAP_TIMEOUT", 0.2), ("TABLE_LOOK", 0.005), ("ROUTER_NAMES_S", 0.05),
                              ("ANSWER_S", 0.05)):
            monkeypatch.setattr(dht_service, name, seconds)
        monkeypatch.setattr(socket, "getaddrinfo", net.lookup)
        return dht_service.DHTService(sharing_enabled=lambda: True, http_port=8801, state_store=store)
    return make


def _nodes(buf):
    return [(socket.inet_ntoa(buf[i:i + 4]), int.from_bytes(buf[i + 4:i + 6], "big")) for i in range(0, len(buf), 6)]


async def _until(done, seconds=5.0):
    async def wait():
        while not done():
            await asyncio.sleep(0.005)
    await asyncio.wait_for(wait(), seconds)


async def _online(dht):
    """The runtimes' first announces and their cycle (_dht_online)."""
    await dht.wait_ready()
    await dht.announce_user("someone#X")
    await dht.announce_node()
    await dht.hold_offer({"mbdump"})
    await dht.periodic_reannounce()


def _run(scene):
    asyncio.run(asyncio.wait_for(scene(), 20))


async def _stopped(dht, online):
    online.cancel()
    await dht.stop()


# -- the way in ---------------------------------------------------------------------------

@pytest.mark.parametrize("away", ["address", "names", "line"])
@pytest.mark.parametrize("saved", [False, True])
def test_a_node_started_without_the_network_joins_at_the_first_word_and_tells_its_keys(lab, away, saved):
    net = Net(**{away: False, "line": away == "address"})  # with no names there is no answer either
    store = Store(_table(NODES) if saved else None)
    dht, late = lab(net, store), []
    dht.set_joined_listener(lambda: late.append(dht.bootstrapped))

    async def scene():
        await dht.start()
        online = asyncio.create_task(_online(dht))
        assert await dht.wait_ready(5)                     # a dead network holds nobody past the window
        session = dht._session
        await _until(lambda: len(session.announced) >= 3 and dht._fill_task.done())
        assert not dht.bootstrapped and late == [] and store.saves == []
        assert session.heard(NODE_KEY) == 0
        net.address = net.names = net.line = True          # the network is there; nothing in the session moves
        assert session.table == 0
        dht.network_answers()
        await _until(lambda: session.heard(NODE_KEY))
        assert dht.bootstrapped and late == [True]
        await _until(lambda: store.saves)
        assert set(store.saves) == {_table(NODES[:80])}    # usable ones alone
        assert len(session.routers) == len(dht_service.DHT_ROUTERS)        # once each, however often asked
        await _until(lambda: session.heard(dht_service.capability_infohash("mbdump")))
        for key in (NODE_KEY, USER_KEY):
            assert session.heard(key) == 1
        begun = session.begun
        dht.network_answers()                              # the other words of the same return
        dht.network_answers()
        await asyncio.sleep(0.1)
        assert session.heard(NODE_KEY) == 1 and late == [True] and session.begun == begun
        await _stopped(dht, online)
    _run(scene)


def test_a_node_never_offline_does_nothing_twice(lab):
    """The words of its start come while its table fills (the address, the
    master's stream): none of them asks again, nor those of a day."""
    net, store, late = Net(slow=True), Store(_table(NODES)), []
    dht = lab(net, store)
    dht.set_joined_listener(lambda: late.append(1))

    async def scene():
        await dht.start()
        online = asyncio.create_task(_online(dht))
        session = dht._session
        assert session.settings["dht_bootstrap_nodes"] == "" and session.settings["enable_dht"] is False
        await _until(lambda: session.table)
        session.table = 0                                  # asked, and nobody has answered yet
        dht.network_answers()
        await asyncio.sleep(0.02)
        for session.table in range(1, 16):
            dht.network_answers()
            await asyncio.sleep(0.01)
        session.table = 80
        await _until(lambda: len(session.announced) >= 3)
        assert dht.bootstrapped and session.begun == 1 and session.fed == []
        # the saved table's nodes and the routers, in the one beginning
        assert set(session.seeds) == set(NODES) | set(session.routers) and len(session.routers) == 4
        for _ in range(20):
            dht.network_answers()
        await asyncio.sleep(0.1)
        assert session.begun == 1 and session.fed == [] and late == []
        assert set(net.asked) == {host for host, _ in dht_service.DHT_ROUTERS}
        assert [k for k, _ in session.announced].count(NODE_KEY) == 1
        await _stopped(dht, online)
    _run(scene)


def test_a_running_node_whose_address_went_joins_again_without_the_names(lab, monkeypatch):
    """libtorrent closes the address's socket and its DHT node with it, and
    gives the next address's an empty table and no way in — in its own time:
    the word may come before it has heard."""
    net, store, late = Net(), Store(), []
    dht = lab(net, store)
    dht.set_joined_listener(lambda: late.append(1))

    async def scene():
        await dht.start()
        online = asyncio.create_task(_online(dht))
        session = dht._session
        await _until(lambda: len(session.announced) >= 3 and store.saves)
        net.unheard_move, session.routers[:], dht._routers = True, [], set()
        dht._found.clear()
        monkeypatch.setattr(socket, "getaddrinfo", lambda *a: time.sleep(0.01) or _no_names())
        dht.network_answers()                              # the address came back; the names have not
        dht.reannounce_now()                               # as the runtimes follow a move (_lan_moved)
        assert dht._ready.is_set()                         # no lookup waits on it: chat has further ways
        await _until(lambda: session.heard(NODE_KEY) == 2)
        await asyncio.sleep(0.1)
        assert [k for k, _ in session.announced].count(NODE_KEY) == 2      # the keys did, and were told once
        assert all(table for _, table in session.announced)
        assert len(session.seeds) == dht_service.JOIN_NODES and set(session.seeds) <= set(NODES[:80])
        assert late == []                                  # its start had a network
        await _stopped(dht, online)
    _run(scene)


def _no_names(*_a, **_kw):
    raise socket.gaierror(-3, "Temporary failure in name resolution")


def test_a_word_within_the_window_asks_anew(lab, monkeypatch):
    """The address comes before the names; the next word is not swallowed by
    the wait the first began."""
    net = Net(address=False)
    dht = lab(net)
    monkeypatch.setattr(dht_service, "DHT_BOOTSTRAP_TIMEOUT", 5)

    async def scene():
        await dht.start()
        await _until(lambda: len(net.asked) == 4)
        net.address, net.names = True, False
        dht.network_answers()
        await _until(lambda: len(net.asked) == 8)
        assert not dht.bootstrapped
        net.names = True
        dht.network_answers()
        await _until(lambda: dht.bootstrapped, 1)
        assert dht._let_go is False                        # within the window: the start itself went on with it
        await dht.stop()
    _run(scene)


def test_a_flapping_link_holds_nobody_longer_than_the_window_and_storms_nobody(lab):
    net = Net(line=False)
    dht = lab(net, Store())

    async def scene():
        loop = asyncio.get_running_loop()
        await dht.start()
        session, began = dht._session, loop.time()
        ready = asyncio.create_task(dht.wait_ready())
        while not ready.done():
            dht.network_answers()                          # a word every 5 ms, none of them good
            await asyncio.sleep(0.005)
        assert loop.time() - began < 0.4 and session.announced == []
        # those asked are given their time to answer before the next word asks
        assert 2 <= session.begun <= (loop.time() - began) / dht_service.ANSWER_S + 1
        await dht.stop()
        assert dht._window is None
    _run(scene)


def test_a_table_that_grows_past_the_window_is_waited_for(lab):
    """A slow network is no dead one: the start goes on at its window's end,
    and what it did without the table gets its due once that is usable."""
    net, late = Net(slow=True), []
    dht = lab(net, Store())
    dht.set_joined_listener(lambda: late.append(1))

    async def scene():
        await dht.start()
        await _until(lambda: dht._session.table)
        for dht._session.table in range(2, 20):            # 0.36 s to the window's 0.2
            await asyncio.sleep(0.02)
        assert dht._ready.is_set() and not dht.bootstrapped and not dht._fill_task.done()
        dht._session.table = 20
        await _until(lambda: late)
        assert dht.bootstrapped and dht._session.begun == 1
        await dht.stop()
    _run(scene)


def test_a_thin_table_with_somebody_in_it_is_added_to_and_never_emptied(lab):
    dht = lab(Net(), Store())

    async def scene():
        await dht.start()
        await _until(lambda: dht.bootstrapped and dht._fill_task.done())
        session = dht._session
        session.table = 12
        dht.network_answers()
        await _until(lambda: session.fed)
        assert session.table == 12 and session.begun == 1
        assert len(session.fed) == dht_service.JOIN_NODES and set(session.fed) <= set(NODES[:80])
        assert dht._ready.is_set()                         # it answers lookups meanwhile
        await dht.stop()
    _run(scene)


# -- the routers' names --------------------------------------------------------------------

def test_one_router_without_an_address_leaves_the_others(lab, monkeypatch):
    net = Net()
    dht = lab(net)
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, *a, **kw: net.lookup(host, port)
                        if host != "router.utorrent.com" else _no_names())

    async def scene():
        await dht.start()
        await _until(lambda: dht.bootstrapped)
        assert len(dht._session.routers) == 3
        await dht.stop()
    _run(scene)


@pytest.mark.parametrize("silent, asked", [("router.utorrent.com", 2), ("router.bittorrent.com", 0)])
@pytest.mark.parametrize("saved", [False, True])
def test_a_name_nobody_answers_holds_neither_the_start_nor_the_exit(lab, silent, asked, saved):
    """The resolver waits 10 s for one. The DHT begins with the others and
    the saved nodes; with nobody known, at the first name answered."""
    net = Net(silent=[silent])
    dht = lab(net, Store(_table(NODES) if saved else None))

    async def scene():
        await dht.start()
        session = dht._session
        if asked or saved:
            await _until(lambda: dht.bootstrapped, 1)
            assert len(session.routers) == asked and len(session.seeds) == asked + (len(NODES) if saved else 0)
        else:
            assert await dht.wait_ready(1) and session.begun == 0
            for _ in range(5):                             # no word begins another asking beside it
                dht.network_answers()
                await asyncio.sleep(0.01)
            assert net.asked == [silent]
            net.release.set()
            await _until(lambda: dht.bootstrapped, 1)
            assert session.routers
        await dht.stop()
    began = time.monotonic()
    _run(scene)
    assert time.monotonic() - began < 3                    # the loop's close waits for no lookup
    net.release.set()


def test_a_name_answered_after_the_ask_is_asked_with_if_nobody_answered(lab):
    net = Net(silent=["router.utorrent.com"], line=False)
    dht = lab(net)

    async def scene():
        await dht.start()
        session = dht._session
        await _until(lambda: session.begun)
        net.line = True                                    # and no word says so
        await asyncio.sleep(0.05)
        assert session.table == 0
        net.release.set()
        await _until(lambda: dht.bootstrapped, 1)
        assert len(session.routers) >= 3
        await dht.stop()
    _run(scene)


def test_a_word_during_the_last_name_has_the_names_asked_once_more(lab, monkeypatch):
    """That name's last try may have gone out before the network was there:
    it fails, and the others were over."""
    net, over = Net(names=False), threading.Event()
    dht, last = lab(net), dht_service.DHT_ROUTERS[-1][0]

    def lookup(host, *a, **kw):
        if host == last and not over.is_set():
            net.asked.append(host)
            net.still.set()
            over.wait(10)
            raise socket.gaierror(-3, "Temporary failure in name resolution")
        return net.lookup(host, *a, **kw)
    monkeypatch.setattr(socket, "getaddrinfo", lookup)

    async def scene():
        await dht.start()
        await _until(lambda: last in net.asked)
        net.names = True
        dht.network_answers()                              # the one word of this return
        await asyncio.sleep(0.3)                           # past the word's own window
        assert not dht.bootstrapped and len(net.asked) == 4
        over.set()
        await _until(lambda: dht.bootstrapped, 1)
        await asyncio.sleep(0.05)
        assert len(net.asked) == 8
        await dht.stop()
    _run(scene)


def test_a_failure_that_is_no_networks_is_said(lab, monkeypatch, caplog):
    dht = lab(Net())

    def broken(*_a):
        raise ValueError("not the network")
    monkeypatch.setattr(Session, "add_dht_router", broken)

    async def scene():
        await dht.start()
        assert await dht.wait_ready(5) and not dht.bootstrapped
        await dht.stop()
    _run(scene)
    assert "filling the routing table failed" in caplog.text and "not the network" in caplog.text


def test_a_start_stopped_within_its_window_leaves_nothing_behind(lab, caplog):
    dht = lab(Net(address=False))

    async def scene():
        await dht.start()
        await dht.stop()
        await asyncio.sleep(0.3)
        assert not dht._ready.is_set()
    _run(scene)
    assert "DHT bootstrap: 0 nodes" not in caplog.text


# -- the keys' cycle -------------------------------------------------------------------------

def test_the_keys_cycle_is_the_word_of_a_node_no_other_reaches(lab):
    """No account and no address of its own to hear (a bridged container), or
    the master away: the cycle that spoke to an empty table asks the way in."""
    net, late = Net(names=False), []
    dht = lab(net, Store())
    dht.set_joined_listener(lambda: late.append(1))

    async def scene():
        await dht.start()
        online = asyncio.create_task(_online(dht))
        await dht.wait_ready()
        await _until(lambda: len(dht._session.announced) >= 3 and dht._fill_task.done())
        net.names = True
        dht.reannounce_now()                               # its turn, 15 minutes on
        await _until(lambda: dht._session.heard(NODE_KEY))
        assert late == [1]
        await _stopped(dht, online)
    _run(scene)


def test_a_table_libtorrent_filled_by_itself_is_said_at_the_cycle(lab):
    """Names and no answer: libtorrent holds the routers and tries them again
    every ten minutes, and tells nobody."""
    net, late = Net(line=False), []
    dht = lab(net, Store())
    dht.set_joined_listener(lambda: late.append(1))

    async def scene():
        await dht.start()
        online = asyncio.create_task(_online(dht))
        await dht.wait_ready()
        await _until(lambda: len(dht._session.announced) >= 3 and dht._fill_task.done())
        net.line, dht._session.table = True, 80
        dht.reannounce_now()
        await _until(lambda: late)
        assert dht._session.begun == 1 and dht.bootstrapped                # its table is left alone
        await _stopped(dht, online)
    _run(scene)


# -- the snapshot --------------------------------------------------------------------------

@pytest.mark.parametrize("nodes, saved", [(0, False), (19, False), (20, True)])
def test_a_thin_table_is_never_saved_over_a_usable_one(lab, nodes, saved):
    """The window's end, every keys cycle and the stop each wrote what the
    network had left: a start without it made the next one cold too."""
    store = Store(_table(NODES))
    dht = lab(Net(), store)

    async def scene():
        await dht.start()
        await _until(lambda: store.saves)
        store.saves.clear()
        dht._session.table = nodes
        dht._save_state()
        assert bool(store.saves) is saved
        assert len(dht._last_nodes()) == (nodes if saved else 80)
        store.saves.clear()
        await dht.stop()
        assert bool(store.saves) is saved
    _run(scene)


# -- the rare tail -------------------------------------------------------------------------

def test_the_rare_tail_is_not_told_to_an_empty_table(lab, monkeypatch):
    monkeypatch.setattr(dht_service, "TAIL_IDLE_RECHECK", 0.02)
    monkeypatch.setattr(dht_service, "REANNOUNCE_INTERVAL", 0.02)
    net = Net(line=False)
    dht = lab(net)

    async def scene():
        await dht.start()
        await dht.wait_ready()
        await dht.announce_artists(["a", "b"])
        dht.set_tail_enabled(True)
        dht._running = True
        tail = asyncio.create_task(dht._reannounce_tail())
        await asyncio.sleep(0.1)
        assert dht._session.announced == []
        dht._session.table = 80
        await _until(lambda: len({k for k, _ in dht._session.announced}) == 2)
        tail.cancel()
        await dht.stop()
    _run(scene)


# -- the launcher's wiring --------------------------------------------------------------------

class Dht:
    """The service as a runtime speaks to it."""

    def __init__(self, bootstrapped=True):
        self.bootstrapped, self.said, self.is_available = bootstrapped, [], True

    def __getattr__(self, name):
        def call(*args):
            self.said.append(name)
        return call

    async def _done(self, *_a):
        return True
    wait_ready = announce_user = announce_node = periodic_reannounce = announce_artists = _done


class Walk:
    def __init__(self):
        self.first_source, self.asked = asyncio.Event(), []

    async def db(self, fn, *_a):
        return [] if fn.__name__.endswith("uuids") else None

    def request(self, why):
        self.asked.append(why)


class Client:
    def __init__(self):
        self.asked = 0

    def recheck_reachability(self):
        self.asked += 1


def _launcher(monkeypatch, dht):
    from desktop import node_identity
    from desktop.p2p import p2p_manager
    monkeypatch.setattr(node_identity, "get_account_info", lambda: None)
    manager = p2p_manager.P2PManager.__new__(p2p_manager.P2PManager)
    manager._dht_service, manager._walk, manager._chat_client = dht, Walk(), Client()
    manager._lan_discovery = SimpleNamespace(update_enriched_count=lambda n: None, beacon_now=lambda: None)
    manager._cert_state, manager.told, manager._reannounce_task = None, [], None
    manager._notify_blocking = manager.told.append

    async def nothing(*_a):
        return None
    manager._hold_offer = nothing
    return manager


@pytest.mark.parametrize("bootstrapped", [True, False])
def test_the_launchers_first_source_is_a_dht_that_answered(monkeypatch, bootstrapped):
    async def scene():
        manager = _launcher(monkeypatch, Dht(bootstrapped))
        await manager._dht_online(lambda _msg: None)
        assert manager._walk.first_source.is_set() is bootstrapped and manager._walk.asked == []
    _run(scene)


def test_the_launcher_gives_a_late_dht_its_due(monkeypatch):
    async def scene():
        manager = _launcher(monkeypatch, Dht())
        manager._dht_joined()
        assert manager._walk.first_source.is_set() and manager._walk.asked == ["dht"]
        assert manager._chat_client.asked == 1             # the start's probe found nobody
        await _until(lambda: manager.told)
        assert manager.told == ["sautium_internet"]        # the backend's process hears it
        manager._chat_client = None                        # no account yet
        manager._dht_joined()
    _run(scene)


def test_the_launcher_hands_every_word_to_the_dht(monkeypatch):
    async def scene():
        dht = Dht()
        manager = _launcher(monkeypatch, dht)
        manager._diag = SimpleNamespace(master_reachable=lambda addr: None)
        manager._master_reachable(("192.0.2.1", 8801))
        assert dht.said == ["network_answers"]
        manager._volunteer, manager._verdict = None, "unknown"
        manager._apply_relay_role = dht._done
        await manager._apply_reachability("reachable", "", 8801)
        assert dht.said == ["network_answers"] * 2 + ["set_verdict"]
        await _until(lambda: len(manager.told) == 2)
    _run(scene)
    from desktop.p2p import p2p_manager
    assert "set_joined_listener(self._dht_joined)" in inspect.getsource(p2p_manager.P2PManager)


# -- the Docker node's -----------------------------------------------------------------------------

def _main(monkeypatch):
    backend = Path(__file__).resolve().parents[2] / "backend"
    if str(backend) not in sys.path:
        sys.path.insert(0, str(backend))
    monkeypatch.chdir(backend)                             # main mounts static/ relative to its directory
    import main
    return main


def test_a_docker_node_hands_every_word_to_the_dht_and_gives_a_late_one_its_due(monkeypatch):
    main = _main(monkeypatch)
    import p2p_chat
    import seed_import
    words = []
    monkeypatch.setattr(seed_import, "internet_answers", lambda: words.append(1))

    async def scene():
        dht, walk, client = Dht(), Walk(), Client()
        monkeypatch.setattr(main, "_dht_service", dht)
        monkeypatch.setattr(main, "_sync_walk", walk)
        monkeypatch.setattr(p2p_chat, "chat_client", lambda: client)
        main._internet_answers()                           # the master's mailbox, the DHT's own start
        assert dht.said == ["network_answers"] and words == [1]
        await main._address_at_watch(None)                 # no address yet: its coming is the watch's word
        assert dht.said == ["network_answers"]
        monkeypatch.setattr(main, "_dht_began_at", "192.0.2.7")
        await main._address_at_watch("192.0.2.7")          # the DHT began with it
        assert dht.said == ["network_answers"]
        monkeypatch.setattr(main, "_dht_began_at", None)
        await main._address_at_watch("192.0.2.7")          # it came between the DHT's start and the watch
        assert dht.said == ["network_answers"] * 2
        main._dht_joined()
        assert walk.first_source.is_set() and walk.asked == ["dht"] and client.asked == 1 and len(words) == 2
        # nothing built yet (the mailbox connects before the DHT starts), and the master, which runs no client
        monkeypatch.setattr(main, "_dht_service", None)
        monkeypatch.setattr(main, "_sync_walk", None)
        monkeypatch.setattr(p2p_chat, "chat_client", lambda: None)
        main._internet_answers()
        main._dht_joined()
        await main._address_at_watch("192.0.2.7")
    _run(scene)
    source = (Path(main.__file__)).read_text(encoding="utf-8")
    assert "_dht_began_at = default_source()\n            await _dht_service.start()" in source
    assert "on_connected=_internet_answers)" in source and "set_joined_listener(_dht_joined)" in source
    assert "_sync_walk is not None and _dht_service.bootstrapped:" in source


def test_a_docker_nodes_verdict_and_master_stream_are_words(monkeypatch):
    main = _main(monkeypatch)
    import p2p_chat
    import seed_import
    from desktop.p2p import chat_client, chat_service, master_node
    import diag_node
    monkeypatch.setattr(seed_import, "internet_answers", lambda: None)
    dht, built = Dht(), {}
    monkeypatch.setattr(main, "_dht_service", dht)
    monkeypatch.setattr(main, "_wake_volunteer", lambda: None)
    monkeypatch.setattr(main, "_relays", lambda: True)
    monkeypatch.setattr(main, "_hold_offer", dht._done)

    class Built:
        def __init__(self, _store, **deps):
            built.update(deps)
            self.dht = deps.get("dht")

        start = stop = dht._done
    monkeypatch.setattr(chat_client, "ChatClient", Built)
    monkeypatch.setattr(chat_service, "ChatService", lambda *a: None)
    monkeypatch.setattr(master_node, "is_master", lambda: False)
    monkeypatch.setattr(p2p_chat, "_keys", lambda: ({"public_key_hex": "ab", "node_id": "n", "invite_code": "c"},
                                                    b"", None))
    monkeypatch.setattr(diag_node, "worker", lambda **_kw: SimpleNamespace(master_reachable=lambda addr: None,
                                                                          warrant=None))
    monkeypatch.setattr(diag_node, "start", dht._done)
    monkeypatch.setattr(diag_node, "stop", dht._done)
    monkeypatch.setattr(p2p_chat, "_client", None)
    monkeypatch.setattr(p2p_chat, "_client_deps", {"dht": dht})
    from config import settings
    monkeypatch.setattr(type(settings), "serves_peer_surface", property(lambda _s: True))

    async def scene():
        monkeypatch.setattr(p2p_chat, "_client_lock", asyncio.Lock())
        for status in ("unknown", "cgnat", "reachable"):
            await main._apply_reachability(status, "", 8801)
        assert dht.said == ["set_verdict"] * 3 + ["network_answers"]
        await p2p_chat.start_client()
        built["on_master_reachable"](("192.0.2.1", 8801))
        assert dht.said[-1] == "network_answers" and len(dht.said) == 5
        await p2p_chat.stop_client()
    _run(scene)


# -- a real session ------------------------------------------------------------------------------

def test_a_real_session_is_given_the_routers_and_the_last_tables_nodes(monkeypatch):
    """What libtorrent does with it, by its own log and with no node to
    answer: one beginning, the routers in it by address and the nodes asked.
    (The names of the test, never the public ones: an address of the
    benchmark range, which nothing routes.)"""
    lt = pytest.importorskip("libtorrent")
    net, monitor = Net(names=False), []
    monkeypatch.setattr(socket, "getaddrinfo", net.lookup)
    monkeypatch.setattr(dht_service, "DHT_BOOTSTRAP_TIMEOUT", 0.2)
    real = lt.session_params

    def with_log(settings):
        settings = dict(settings, alert_mask=int(lt.alert.category_t.session_log_notification
                                                 | lt.alert.category_t.dht_log_notification))
        return real(settings)
    fake = SimpleNamespace(**{name: getattr(lt, name) for name in dir(lt) if not name.startswith("__")})
    fake.session_params = with_log
    monkeypatch.setattr(dht_service, "lt", fake)
    state = lt.bencode({b"dht state": {b"nodes": [_table([n]) for n in NODES]}})
    dht = dht_service.DHTService(sharing_enabled=lambda: True, listen_port=0, http_port=8801,
                                 state_store=Store(bytes(state)))
    monkeypatch.setattr(dht, "_handle_alert", lambda alert: monitor.append(alert.message()))

    def said(text):
        return [m for m in monitor if text in m]

    async def scene():
        await dht.start()
        assert dht._last_nodes() == NODES                  # as libtorrent writes a table, read back
        assert await dht.wait_ready(5)
        await asyncio.sleep(0.6)                           # the alerts' next reading
        placed = bool(said("DHT tracker with node id"))    # a DHT node: the machine has an address
        assert len(said("starting DHT, running")) == 1 and said("adding router node") == []
        assert bool(said("bootstrapping with 100 nodes")) is placed        # the saved table's, kept until it began
        assert "dht.libtorrent.org" not in " ".join(monitor)               # no name of its own asked
        monitor.clear()
        net.names = True
        dht.network_answers()
        await _until(lambda: said("starting DHT, running"), 5)
        await asyncio.sleep(0.6)
        assert len(said("starting DHT, running")) == 1     # one beginning, all the routers in it
        assert len(set(said("adding router node"))) == (len(dht_service.DHT_ROUTERS) if placed else 0)
        del monitor[:monitor.index(said("starting DHT, running")[0])]      # the first beginning's last pings
        asked = {node[0] for node in NODES if said(f"-> {node[0]}:{node[1]}")}
        assert len(asked) == (dht_service.JOIN_NODES if placed else 0)
        assert dht._session.is_dht_running()
        await dht.stop()
    _run(scene)
