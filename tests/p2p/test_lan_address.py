"""A node hears its LAN address move as an event (NET-ADDR-1, B-473).

The master's cable was pulled while its Wi-Fi held the same network: the
system moved its traffic to the Wi-Fi, but the node went on naming the
cable's address to its router until a renewal failed 41 minutes later, and
the router's lease kept the port from it 45 minutes more.

- The operating system's word, read as each system gives it: Linux's
  rtnetlink datagrams (several messages each, 4-byte framed), macOS's routing
  socket (one message a read, the ARP entries and cloned host routes every
  new destination makes left out), Windows' NotifyAddrChange and
  NotifyRouteChange (an edge, re-armed before the loop is told) — each fed
  here by a fake: a datagram socket pair, a stand-in for iphlpapi.
- Settled is read to the end: every message queued is read before the table
  is, so a burst is one read and one telling; news during a telling is read
  after it, never lost, never told twice.
- No timer anywhere on that path: the module waits on the feed alone.
- What the runtimes do with the word: the beacon at once, the router's
  mapping followed by its keeper (which re-announces and asks the verdict),
  or — with no keeper — both asked at once; nothing with no default route.
"""

import asyncio
import errno
import inspect
import logging
import socket
import struct
import sys
import threading
from types import SimpleNamespace

import pytest

from desktop.p2p import lan_address
from desktop.p2p.lan_address import (AddressWatch, NetlinkFeed, RouteSocketFeed, WindowsFeed,
                                     source_toward)

WIRED, WIFI = "192.168.7.40", "192.168.7.41"     # a cable and a Wi-Fi on one network


def _nl(kind: int, body: bytes = b"\0" * 12) -> bytes:
    """One rtnetlink message: nlmsghdr (len, type, flags, seq, pid), padded to 4."""
    length = 16 + len(body)
    return struct.pack("=IHHII", length, kind, 0, 0, 0) + body + b"\0" * (-length % 4)


def _rt(kind: int, flags: int = 0) -> bytes:
    """One BSD routing message's header: msglen, version, type, index, pad, flags."""
    return struct.pack("=HBBH2xi", 92, 5, kind, 2, flags) + b"\0" * 80


class Script:
    """The routing table's answers, one read after another: `now` stands
    until the test moves it; every read is counted."""

    def __init__(self, now):
        self.now, self.reads = now, 0

    def __call__(self):
        self.reads += 1
        return self.now


class Fed:
    """A feed the test speaks through: news() as the system would."""

    def __init__(self):
        self.news = None
        self.closed = False

    def open(self, loop, news):
        self.news = news

    def close(self):
        self.closed = True


async def _settle():
    """Let the loop run everything ready, no clock: a few turns."""
    for _ in range(5):
        await asyncio.sleep(0)


# -- the systems' word -------------------------------------------------------------

def _paired(feed_type):
    ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
    ours.setblocking(False)
    return feed_type(sock=ours), theirs


def test_netlink_tells_of_links_addresses_and_routes_and_nothing_else():
    feed, kernel = _paired(NetlinkFeed)
    try:
        assert feed.drain() is False                                     # nothing queued
        kernel.send(_nl(2))                                              # NLMSG_ERROR
        kernel.send(_nl(3))                                              # NLMSG_DONE
        kernel.send(_nl(28))                                             # RTM_NEWNEIGH: no group of ours
        assert feed.drain() is False
        for kind in (16, 17, 20, 21, 24, 25):                            # NEW/DELLINK, NEW/DELADDR, NEW/DELROUTE
            kernel.send(_nl(kind))
            assert feed.drain() is True
        kernel.send(_nl(2) + _nl(3) + _nl(21))                           # several in one datagram, framed
        assert feed.drain() is True
        kernel.send(struct.pack("=IHHII", 8, 20, 0, 0, 0))               # a length shorter than its header
        assert feed.drain() is False                                     # is the end of the datagram
    finally:
        feed.close()
        kernel.close()


def test_a_socket_that_fails_its_read_is_said_once_and_heard_no_more(caplog):
    """Review round 1: an error the read raises is no loop's exception to
    log at every turn — said once; the renewal's check is what is left."""
    feed, kernel = _paired(NetlinkFeed)
    told = []

    class Failing:
        def __init__(self, sock):
            self.sock = sock

        def fileno(self):
            return self.sock.fileno()

        def setblocking(self, flag):
            self.sock.setblocking(flag)

        def recv(self, _n):
            raise OSError(errno.EBADF, "Bad file descriptor")

        def close(self):
            self.sock.close()
    feed._sock = Failing(feed._sock)

    async def scene():
        loop = asyncio.get_running_loop()
        feed.open(loop, lambda: told.append(1))
        kernel.send(_nl(20))
        await _settle()
        assert loop.remove_reader(feed._sock.fileno()) is False          # no longer read
    with caplog.at_level(logging.WARNING, logger=lan_address.logger.name):
        asyncio.run(scene())
    feed.close()
    kernel.close()
    assert told == [] and caplog.text.count("the system's word of address changes stopped") == 1


def test_a_netlink_queue_that_overflowed_is_news():
    """ENOBUFS: the kernel dropped messages for this socket — the table is
    read as if one had come, and the rest of the queue still read."""
    class Overflowed:
        def __init__(self):
            self.reads = [OSError(errno.ENOBUFS, "No buffer space"), _nl(16), BlockingIOError()]

        def recv(self, _n):
            read = self.reads.pop(0)
            if isinstance(read, BaseException):
                raise read
            return read
    feed = NetlinkFeed(sock=Overflowed())
    assert feed.drain() is True and feed._sock.reads == []


def test_the_routing_socket_leaves_out_the_host_routes_every_destination_makes():
    feed, kernel = _paired(RouteSocketFeed)
    try:
        for kind in (0x1, 0x2, 0x3):                                     # ADD, DELETE, CHANGE of a network's route
            kernel.send(_rt(kind))
            assert feed.drain() is True
        kernel.send(_rt(0x1, flags=0x4 | 0x400 | 0x20000))               # a host's: an ARP entry, cloned
        kernel.send(_rt(0x7))                                            # RTM_MISS
        kernel.send(_rt(0xB))                                            # RTM_RESOLVE
        assert feed.drain() is False
        for kind in (0xC, 0xD, 0xE):                                     # NEWADDR, DELADDR, IFINFO
            kernel.send(_rt(kind)[:20])
            assert feed.drain() is True
    finally:
        feed.close()
        kernel.close()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the kernel's own netlink is Linux's")
def test_the_kernels_netlink_socket_opens_unprivileged():
    """No capability asked: the address and route groups are anyone's to hear."""
    sock = NetlinkFeed()._open_socket()
    try:
        assert sock.family == socket.AF_NETLINK
    finally:
        sock.close()


class FakeIphlpapi:
    """iphlpapi and kernel32 as WindowsFeed calls them: events the test
    signals, arms counted, cancels and closes recorded. A cancel completes
    its request — signals its event — unless `stuck`; `refuse`: the arm
    that raises."""

    def __init__(self, stuck=False, refuse=None):
        self.lock = threading.Condition()
        self.signalled = []
        self.armed = {"addr": 0, "route": 0}
        self.cancelled, self.closed = [], []
        self.n = 0
        self.stuck, self.refuse = stuck, refuse

    def event(self, manual=False):
        self.n += 1
        return f"event{self.n}"

    def overlapped(self):
        return SimpleNamespace(hEvent=self.event())

    def notify_addr_change(self, ov):
        self.armed["addr"] += 1
        self.addr = ov

    def notify_route_change(self, ov):
        if self.refuse == "route":
            raise OSError(50, "NotifyRouteChange failed")
        self.armed["route"] += 1
        self.route = ov

    def signal(self, handle):
        with self.lock:
            self.signalled.append(handle)
            self.lock.notify_all()

    set = signal

    def wait_any(self, handles):
        with self.lock:
            while not any(h in self.signalled for h in handles):
                self.lock.wait()
            which = next(i for i, h in enumerate(handles) if h in self.signalled)
            if which:                                     # an auto-reset event; the stop is manual
                self.signalled.remove(handles[which])
            return which

    def cancel(self, ov):
        self.cancelled.append(ov.hEvent)
        if not self.stuck:
            self.signal(ov.hEvent)

    def wait_one(self, handle, ms):
        with self.lock:
            if handle in self.signalled:
                self.signalled.remove(handle)
                return True
            return False

    def close(self, handle):
        self.closed.append(handle)


def test_windows_signals_are_re_armed_before_the_loop_hears_and_the_stop_ends_the_thread():
    api = FakeIphlpapi()

    async def scene():
        heard = asyncio.Event()
        feed = WindowsFeed(api=api)
        feed.open(asyncio.get_running_loop(), heard.set)
        assert api.armed == {"addr": 1, "route": 1}
        api.signal(api.addr.hEvent)
        await asyncio.wait_for(heard.wait(), 5)
        assert api.armed == {"addr": 2, "route": 1}                       # re-armed, before the loop was told
        heard.clear()
        api.signal(api.route.hEvent)
        await asyncio.wait_for(heard.wait(), 5)
        assert api.armed == {"addr": 2, "route": 2}
        thread = feed._thread
        feed.close()
        return thread
    thread = asyncio.run(scene())
    assert not thread.is_alive()
    assert sorted(api.cancelled) == sorted([api.addr.hEvent, api.route.hEvent])
    assert sorted(api.closed) == sorted([api.addr.hEvent, api.route.hEvent, "event1"])   # each once, the stop's last
    assert api.closed[-1] == "event1"


def test_a_cancelled_request_is_seen_to_its_end_before_its_memory_goes(caplog):
    """Review round 1: the kernel writes into a request's OVERLAPPED until it
    completes. One that a cancel did not end is kept, never freed."""
    api = FakeIphlpapi(stuck=True)
    lan_address._UNFINISHED.clear()

    async def scene():
        feed = WindowsFeed(api=api)
        feed.open(asyncio.get_running_loop(), lambda: None)
        feed.close()
    with caplog.at_level(logging.WARNING, logger=lan_address.logger.name):
        asyncio.run(scene())
    assert api.closed == ["event1"]                                      # the stop's alone
    assert lan_address._UNFINISHED == [api.addr, api.route] and "did not end" in caplog.text
    lan_address._UNFINISHED.clear()


def test_an_event_windows_will_not_make_is_said_and_never_holds_the_loop():
    """Review round 2: the watch's thread made the requests' events outside
    what tells the loop it armed — a refusal there held open() for good."""
    api = FakeIphlpapi()
    made = api.overlapped

    def second_refused():
        if api.n >= 2:
            raise OSError(1450, "CreateEventW failed")
        return made()
    api.overlapped = second_refused
    feed, raised, loop = WindowsFeed(api=api), [], asyncio.new_event_loop()

    def opening():
        try:
            feed.open(loop, lambda: None)
        except OSError as e:
            raised.append(e)
    # On a thread of the test's own: a regression holds open() for good,
    # which no wait on the loop could interrupt
    opener = threading.Thread(target=opening, daemon=True)
    opener.start()
    opener.join(10)
    loop.close()
    assert not opener.is_alive() and len(raised) == 1
    assert not feed._thread.is_alive() and api.cancelled == [api.addr.hEvent]
    assert sorted(api.closed) == ["event1", "event2"]                     # the first request's event, the stop's


def test_an_arm_windows_refuses_is_said_and_ends_what_was_armed():
    api = FakeIphlpapi(refuse="route")

    async def scene():
        feed = WindowsFeed(api=api)
        with pytest.raises(OSError):
            feed.open(asyncio.get_running_loop(), lambda: None)
        return feed
    feed = asyncio.run(scene())
    assert not feed._thread.is_alive() and api.cancelled == [api.addr.hEvent]
    assert sorted(api.closed) == ["event1", "event2", "event3"]           # both requests' events and the stop's


def test_the_platforms_feeds():
    feed = lan_address.platform_feed()
    expected = {"linux": NetlinkFeed, "darwin": RouteSocketFeed, "win32": WindowsFeed}
    platform = "linux" if sys.platform.startswith("linux") else sys.platform
    assert type(feed) is expected.get(platform, type(None))


def test_the_routing_tables_answer_is_read_without_a_packet(monkeypatch):
    assert source_toward("127.0.0.1") == "127.0.0.1"

    class Unrouted(socket.socket):
        def connect(self, address):
            raise OSError(101, "Network is unreachable")
    monkeypatch.setattr(lan_address, "socket", SimpleNamespace(socket=Unrouted, AF_INET=socket.AF_INET,
                                                                SOCK_DGRAM=socket.SOCK_DGRAM))
    assert source_toward("192.0.2.1") is None                             # no route there: none


# -- the watch -------------------------------------------------------------------------

def test_a_move_is_told_once_with_both_addresses_and_news_that_moves_nothing_is_not():
    table, feed, told = Script(WIRED), Fed(), []

    async def moved(old, new):
        told.append((old, new))

    async def scene():
        task = asyncio.create_task(AddressWatch(moved, feed=feed, source=table).run())
        await _settle()
        feed.news()                                     # a route of a container's bridge: nothing of ours
        await _settle()
        table.now = WIFI                                # the cable pulled
        feed.news()
        await _settle()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(scene())
    assert told == [(WIRED, WIFI)] and feed.closed


@pytest.mark.parametrize("stands", [WIRED, None])
def test_the_address_a_watch_starts_from_is_told_before_any_move(stands):
    table, feed, told = Script(stands), Fed(), []

    async def opened(address):
        table.now = WIFI                                # moved while the listener is told
        feed.news()
        told.append(address)

    async def moved(old, new):
        told.append((old, new))

    async def scene():
        task = asyncio.create_task(AddressWatch(moved, on_open=opened, feed=feed, source=table).run())
        await _settle()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(scene())
    assert told == [stands, (stands, WIFI)] and feed.closed


def test_a_burst_is_one_read_and_one_telling():
    """What 'settled' means: the reader drains every datagram queued before
    the table is read — a burst that arrived whole is one read."""
    table, told = Script(WIRED), []

    async def moved(old, new):
        told.append((old, new))

    async def scene():
        ours, kernel = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        feed = NetlinkFeed(sock=ours)
        task = asyncio.create_task(AddressWatch(moved, feed=feed, source=table).run())
        await _settle()
        reads = table.reads
        table.now = WIFI
        for kind in (21, 25, 25, 24, 20, 24):           # the cable's address and routes dropped, Wi-Fi's made default
            kernel.send(_nl(kind))
        await asyncio.wait_for(_told(told, 1), 5)
        await _settle()
        assert table.reads - reads == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        kernel.close()
        assert ours.fileno() == -1                      # the watch's end closed its socket
    asyncio.run(scene())
    assert told == [(WIRED, WIFI)]


async def _told(told, n):
    while len(told) < n:
        await asyncio.sleep(0)


def test_news_during_a_telling_is_read_after_it():
    table, feed, told = Script(WIRED), Fed(), []

    async def scene():
        gate = asyncio.Event()

        async def moved(old, new):
            told.append((old, new))
            if len(told) == 1:
                table.now = "10.0.0.5"                  # and again, while the first is followed
                feed.news()
                await gate.wait()
        task = asyncio.create_task(AddressWatch(moved, feed=feed, source=table).run())
        await _settle()
        table.now = WIFI
        feed.news()
        await _settle()
        assert told == [(WIRED, WIFI)]                  # one at a time
        gate.set()
        await _settle()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(scene())
    assert told == [(WIRED, WIFI), (WIFI, "10.0.0.5")]


def test_no_route_is_told_and_the_next_route_is_a_move_even_to_the_address_before():
    """The cable out with no Wi-Fi, then back: what was set up meanwhile may
    have lapsed (a renewal with no route loses the mapping)."""
    table, feed, told = Script(WIRED), Fed(), []

    async def moved(old, new):
        told.append((old, new))

    async def scene():
        task = asyncio.create_task(AddressWatch(moved, feed=feed, source=table).run())
        await _settle()
        table.now = None
        feed.news()
        await _settle()
        table.now = WIRED
        feed.news()
        await _settle()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(scene())
    assert told == [(WIRED, None), (None, WIRED)]


def test_a_failed_following_is_said_and_the_next_move_still_heard(caplog):
    table, feed, told = Script(WIRED), Fed(), []

    async def moved(old, new):
        told.append(new)
        if new == WIFI:
            raise RuntimeError("the router hung up")

    async def scene():
        task = asyncio.create_task(AddressWatch(moved, feed=feed, source=table).run())
        await _settle()
        for now in (WIFI, WIRED):
            table.now = now
            feed.news()
            await _settle()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(scene())
    assert told == [WIFI, WIRED] and "following the move to 192.168.7.41 failed" in caplog.text


def test_a_system_with_no_word_runs_no_watch_and_says_what_is_left(monkeypatch, caplog):
    monkeypatch.setattr(lan_address, "platform_feed", lambda: None)
    with caplog.at_level(logging.INFO, logger=lan_address.logger.name):
        asyncio.run(asyncio.wait_for(AddressWatch(lambda o, n: None).run(), 5))
    assert "checked at each renewal only" in caplog.text


def test_a_feed_the_system_refuses_is_a_warning_and_no_watch(caplog):
    class Refused(Fed):
        def open(self, loop, news):
            raise PermissionError(errno.EACCES, "Permission denied")
    asyncio.run(asyncio.wait_for(AddressWatch(lambda o, n: None, feed=Refused()).run(), 5))
    assert "cannot be heard" in caplog.text


def test_no_timer_on_the_path_from_the_word_to_the_telling(monkeypatch):
    """Event-driven, never a poll (CLAUDE.md): the module waits on the feed
    alone — no sleep, no deadline, no clock — and runs with every timer of
    asyncio's refused."""
    source = inspect.getsource(lan_address)
    for timer in ("sleep(", "wait_for(", "call_later", "call_at", "time.", "timeout"):
        assert timer not in source, timer

    def refused(*_a, **_k):
        raise AssertionError("a timer on the address's path")
    table, feed, told = Script(WIRED), Fed(), []

    async def moved(old, new):
        told.append(new)

    async def scene():
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(asyncio, "sleep", refused)
        monkeypatch.setattr(asyncio, "wait_for", refused)
        monkeypatch.setattr(loop, "call_later", refused)
        monkeypatch.setattr(loop, "call_at", refused)
        task = asyncio.ensure_future(AddressWatch(moved, feed=feed, source=table).run())
        for _ in range(5):
            await _yield(loop)
        table.now = WIFI
        feed.news()
        for _ in range(5):
            await _yield(loop)
        monkeypatch.undo()
        task.cancel()
        return told
    assert asyncio.run(scene()) == [WIFI]


def _yield(loop):
    """One turn of the loop with no timer: a future set on the next turn."""
    done = loop.create_future()
    loop.call_soon(done.set_result, None)
    return done


# -- the runtimes' following -----------------------------------------------------------

class Calls:
    def __init__(self, keeper: bool):
        self.said, self.keeper = [], keeper

    def __getattr__(self, name):
        def call(*_a):
            self.said.append(name)
            return self.keeper if name == "address_moved" else None
        return call


def _launcher(keeper: bool):
    from desktop.p2p import p2p_manager
    manager = p2p_manager.P2PManager.__new__(p2p_manager.P2PManager)
    calls = Calls(keeper)
    manager._lan_discovery = manager._upnp = manager._dht_service = manager._chat_client = calls
    return manager, calls


@pytest.mark.parametrize("keeper", [True, False])
def test_the_launcher_follows_a_move(keeper):
    manager, calls = _launcher(keeper)
    asyncio.run(manager._lan_moved(WIRED, WIFI))
    if keeper:      # the keeper follows, then re-announces and asks the verdict (_mapping_followed)
        assert calls.said == ["beacon_now", "network_answers", "address_moved"]
    else:
        assert calls.said == ["beacon_now", "network_answers", "address_moved",
                              "recheck_reachability", "reannounce_now"]
    calls.said.clear()
    asyncio.run(manager._lan_moved(WIFI, None))
    assert calls.said == ["route_lost"]                 # no route: nothing to set up, the next route told
    calls.said.clear()
    manager._mapping_followed(8801)
    assert calls.said == ["set_announce_port", "recheck_reachability", "reannounce_now"]
    calls.said.clear()
    manager._seen_elsewhere()                           # the DHT's peers see another internet address
    assert calls.said == ["recheck_reachability"]


def test_the_launcher_starts_the_watch_beside_the_keeper_and_stops_it():
    from desktop.p2p import p2p_manager
    source = inspect.getsource(p2p_manager.P2PManager)
    assert "AddressWatch(self._lan_moved).run()" in source
    assert "self._upnp_renewal_task, self._address_watch_task," in source       # cancelled at the stop
    assert "keep_mapped(self._http_port, self._mapping_changed, self._mapping_followed)" in source
    # B-474: the keeper is said before the watch can hear a move — a move
    # while the first mapping is made is the keeper's alone to tell
    assert source.index("self._upnp.will_keep()") < source.index("AddressWatch(self._lan_moved).run()") \
        < source.index("self._upnp.open_ports")
    assert "set_seen_elsewhere_listener(self._seen_elsewhere)" in source


def _main(monkeypatch):
    from pathlib import Path
    backend = Path(__file__).resolve().parent.parent.parent / "backend"
    if str(backend) not in sys.path:
        sys.path.insert(0, str(backend))
    monkeypatch.chdir(backend)                          # main mounts static/ relative to its directory
    import main
    return main


@pytest.mark.parametrize("keeper", [True, False])
def test_a_host_networked_node_follows_a_move(monkeypatch, keeper):
    """backend/main: the same following as the launcher's, on the Pi."""
    main = _main(monkeypatch)
    import p2p_chat
    calls = Calls(keeper)
    for name in ("_lan_discovery", "_upnp", "_dht_service"):
        monkeypatch.setattr(main, name, calls)
    monkeypatch.setattr(p2p_chat, "chat_client", lambda: calls)
    asyncio.run(main._lan_moved(WIRED, WIFI))
    if keeper:
        assert calls.said == ["beacon_now", "network_answers", "address_moved"]
    else:
        assert calls.said == ["beacon_now", "network_answers", "address_moved",
                              "recheck_reachability", "reannounce_now"]
    calls.said.clear()
    asyncio.run(main._lan_moved(WIFI, None))
    assert calls.said == ["route_lost"]
    calls.said.clear()
    main._peer_port_followed(8801)
    assert calls.said == ["set_announce_port", "recheck_reachability", "reannounce_now"]
    calls.said.clear()
    main._seen_elsewhere()
    assert calls.said == ["recheck_reachability"]
    source = inspect.getsource(main)
    assert "AddressWatch(_lan_moved, on_open=_address_at_watch).run()" in source and \
        "keep_mapped(_listen_port(), _peer_port_mapped, _peer_port_followed)" in source and \
        "set_seen_elsewhere_listener(_seen_elsewhere)" in source


def test_a_host_networked_node_says_its_keeper_once_its_surface_listens(monkeypatch):
    """B-474's second window: a move heard while the first mapping is made
    is the keeper's first round's to tell, never the runtime's as well — so
    the keeper is said before the open. Not before the peer surface
    listens: one that never does runs no keeper, and a move meanwhile is
    the runtime's own to tell (review round 1 of NET-ADDR-2)."""
    main = _main(monkeypatch)

    class Kept(Calls):
        async def keep_mapped(self, *_a):
            self.said.append("keep_mapped")
            self.running.set()
            await asyncio.Event().wait()
    calls = Kept(True)
    monkeypatch.setattr(main, "_upnp", calls)
    monkeypatch.setattr(main, "_peer_ready", asyncio.Event())

    async def scene():
        calls.running = asyncio.Event()
        task = asyncio.create_task(main._map_peer_port())
        await _settle()
        waiting = list(calls.said)
        main._peer_ready.set()
        await asyncio.wait_for(calls.running.wait(), 10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return waiting, calls.said
    waiting, said = asyncio.run(scene())
    assert waiting == []                                 # the surface not listening: no keeper said
    assert said == ["will_keep", "open_ports", "keep_mapped"]


def _dht(monkeypatch):
    from desktop.p2p import dht_service
    monkeypatch.setattr(dht_service, "MIN_ANNOUNCE_SPACING", 0.001)
    monkeypatch.setattr(dht_service, "REANNOUNCE_INTERVAL", 3600)          # never by its timer in a test
    monkeypatch.setattr(dht_service, "lt", SimpleNamespace(sha1_hash=bytes), raising=False)
    sent = []
    dht = dht_service.DHTService(sharing_enabled=lambda: True, http_port=8801)
    dht._session = SimpleNamespace(dht_announce=lambda key, port, flags: sent.append(port),
                                   status=lambda: SimpleNamespace(dht_nodes=80))
    dht.bootstrapped = True
    dht._running = True
    return dht, sent


def test_a_move_re_announces_the_keys_at_once(monkeypatch):
    dht, sent = _dht(monkeypatch)

    async def scene():
        dht._lane.start()
        task = asyncio.create_task(dht._reannounce_keys())
        await asyncio.sleep(0.05)
        assert sent == []                               # the start announced them: the cycle waits its interval
        dht.reannounce_now()
        while not sent:
            await asyncio.sleep(0.01)
        dht._running = False
        task.cancel()
        await dht._lane.stop()
    asyncio.run(asyncio.wait_for(scene(), 10))
    assert sent == [8801]                               # the node key (no user, no capability held here)


def test_announces_let_out_again_go_at_once(monkeypatch):
    """The verdict at the port announced, after one that held them: the keys
    cycle runs now, not at its next turn — and a gate that holds them runs
    nothing."""
    dht, sent = _dht(monkeypatch)

    async def scene():
        dht._lane.start()
        task = asyncio.create_task(dht._reannounce_keys())
        await asyncio.sleep(0)
        dht.set_verdict("unreachable", None)
        await asyncio.sleep(0.05)
        assert sent == [] and not dht._keys_now.is_set()
        dht.set_verdict("reachable", 8801)
        while not sent:
            await asyncio.sleep(0.01)
        dht._running = False
        task.cancel()
        await dht._lane.stop()
    asyncio.run(asyncio.wait_for(scene(), 10))
    assert sent == [8801]


def test_announces_let_out_before_the_cycle_runs_go_as_it_starts(monkeypatch):
    """Review round 1: the gate opened while the start's announces were
    held, before the keys cycle ran — its first turn is at once, not an
    interval on."""
    dht, sent = _dht(monkeypatch)
    dht.set_verdict("unreachable", None)
    dht.set_verdict("reachable", 8801)                   # no cycle yet

    async def scene():
        dht._lane.start()
        task = asyncio.create_task(dht._reannounce_keys())
        while not sent:
            await asyncio.sleep(0.01)
        dht._running = False
        task.cancel()
        await dht._lane.stop()
    asyncio.run(asyncio.wait_for(scene(), 10))
    assert sent == [8801]


def test_the_beacon_goes_out_at_once_from_the_new_address(monkeypatch):
    from desktop.p2p import lan_discovery
    beacon = lan_discovery.LANDiscovery(sync_port=8801, node_id="ab" * 32)
    monkeypatch.setattr(lan_discovery.LANDiscovery, "_get_broadcast_addresses", staticmethod(lambda: []))
    sent = []
    beacon._sock = SimpleNamespace(sendto=lambda data, addr: sent.append(addr))
    beacon._running, beacon._sharing = True, True

    async def scene():
        task = asyncio.create_task(beacon._broadcast_loop(asyncio.get_running_loop()))
        while not sent:
            await asyncio.sleep(0.01)
        beacon.beacon_now()                              # 30 s before its next interval
        while len(sent) < 2:
            await asyncio.sleep(0.01)
        beacon._running = False
        task.cancel()
    asyncio.run(asyncio.wait_for(scene(), 10))
    beacon._pool.shutdown(wait=False)
    assert len(sent) == 2
