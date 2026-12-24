"""Where this node stands on its LAN, and the moment that moves.

A node's LAN address is the one its default route leaves from: what the
router's mapping of the peer port names, what LAN peers see its beacon come
from. It moves — a cable pulled while Wi-Fi holds the same network, a laptop
carried to another, a lease renewed with another address — and what was set
up for the old one stops leading here: the master's mapping kept naming the
address its cable had, and the master was off the internet until the
router's lease ran out (B-473).

The operating system says when its addresses and routes change — netlink on
Linux, a routing socket on macOS, NotifyAddrChange/NotifyRouteChange on
Windows — and AddressWatch hears it: no timer, no poll. It reads the table
once the kernel's news is read to its end and tells its listener when the
default route's source moved.

What "settled" means here. The kernel announces each change it makes as it
makes it, and a daemon's one change of the network (a cable pulled: the
link's addresses dropped, its routes dropped, the other link's route made
the default) is a burst of messages over some milliseconds, with no message
that says the burst is over. So the watch never decides from a message: it
reads every message queued on the socket, then reads the routing table, and
acts on the table. A message that arrives after that read is news again and
asks again; what is acted on is always the table as read after the queue ran
dry, and the follower compares that with what is set up (the router's
mapping names the address read fresh at that moment), so a burst read
half-way converges on the next read and never acts on a guess of when it
ends. Windows has no queue — its notification is an edge — and is re-armed
before the loop is told, so a change during the read is a new signal.

A bridge-networked container hears only its own namespace: its veth's
address, which does not move while the container lives. The host's LAN
address moves under Docker's NAT, and such a node maps nothing itself (its
peer port reaches it through the host's forward), so it runs no watch.
"""

import asyncio
import errno
import logging
import socket
import struct
import sys
import threading
from typing import Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

# RFC 5737's documentation network: no route of its own anywhere, so the
# kernel answers for it with the default route. A UDP connect sends nothing.
_UNROUTED = "192.0.2.1"


def source_toward(host: str) -> Optional[str]:
    """The address this machine sends to `host` from — the routing table's
    answer at this moment, read by a UDP connect that sends no packet. None
    where no route leads there."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((host, 9))
            source = s.getsockname()[0]
    except OSError:
        return None
    return None if source == "0.0.0.0" else source


def default_source() -> Optional[str]:
    """The address the default route leaves from, None with no default route."""
    return source_toward(_UNROUTED)


# -- the operating system's word -------------------------------------------------------

class _SocketFeed:
    """A kernel socket that speaks when addresses or routes change, read on
    the loop as it becomes readable (Linux, macOS). `sock`: a test's."""

    def __init__(self, sock: Optional[socket.socket] = None):
        self._sock = sock
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def _open_socket(self) -> socket.socket:
        raise NotImplementedError

    def _relevant(self, message: bytes) -> bool:
        raise NotImplementedError

    def open(self, loop: asyncio.AbstractEventLoop, news: Callable[[], None]) -> None:
        if self._sock is None:
            self._sock = self._open_socket()
        self._sock.setblocking(False)
        self._loop = loop

        def readable() -> None:
            try:
                told = self.drain()
            except OSError as e:
                logger.warning("LAN address: the system's word of address changes stopped (%s) — "
                               "the router's mapping is checked at each renewal only", e)
                loop.remove_reader(self._sock.fileno())
                return
            if told:
                news()
        loop.add_reader(self._sock.fileno(), readable)

    def drain(self) -> bool:
        """Every message queued, read to the end: True where one told of an
        address or a route — or where the queue overflowed (ENOBUFS: news was
        lost, so the table is read as if some came)."""
        told = False
        while True:
            try:
                message = self._sock.recv(65536)
            except BlockingIOError:
                return told
            except OSError as e:
                if e.errno != errno.ENOBUFS:
                    raise
                told = True
                continue
            if not message:
                return told
            told = told or self._relevant(message)

    def close(self) -> None:
        if self._sock is None:
            return
        if self._loop is not None and not self._loop.is_closed():
            self._loop.remove_reader(self._sock.fileno())
        self._sock.close()
        self._sock = None


# Linux rtnetlink: the multicast groups of links, IPv4 addresses and IPv4
# routes, and the messages they carry (linux/rtnetlink.h). Links too: where a
# link's carrier goes while its addresses and routes stay (a daemon that
# keeps them, ignore_routes_with_linkdown), the kernel's route lookup moves
# with no address or route message.
RTMGRP_LINK = 0x1
RTMGRP_IPV4_IFADDR = 0x10
RTMGRP_IPV4_ROUTE = 0x40
RTM_NEWLINK, RTM_DELLINK = 16, 17
RTM_NEWADDR, RTM_DELADDR, RTM_NEWROUTE, RTM_DELROUTE = 20, 21, 24, 25
_NLMSGHDR = struct.Struct("=IHHII")


class NetlinkFeed(_SocketFeed):
    """Linux: an rtnetlink socket joined to the link, IPv4 address and IPv4
    route groups (the standard library's socket; no dependency). A datagram
    may hold several messages, each nlmsghdr-framed and 4-byte aligned."""

    def _open_socket(self) -> socket.socket:
        sock = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, socket.NETLINK_ROUTE)
        sock.bind((0, RTMGRP_LINK | RTMGRP_IPV4_IFADDR | RTMGRP_IPV4_ROUTE))
        return sock

    def _relevant(self, datagram: bytes) -> bool:
        offset = 0
        while offset + _NLMSGHDR.size <= len(datagram):
            length, kind, _flags, _seq, _pid = _NLMSGHDR.unpack_from(datagram, offset)
            if length < _NLMSGHDR.size:
                return False
            if kind in (RTM_NEWLINK, RTM_DELLINK, RTM_NEWADDR, RTM_DELADDR, RTM_NEWROUTE, RTM_DELROUTE):
                return True
            offset += (length + 3) & ~3
        return False


# BSD routing socket (macOS's net/route.h): one message per read. A route's
# message names a host route too — the ARP entries and cloned routes every new
# destination makes — and those say nothing of where this node stands.
RTM_ADD, RTM_DELETE, RTM_CHANGE = 0x1, 0x2, 0x3
RTM_NEWADDR_BSD, RTM_DELADDR_BSD, RTM_IFINFO = 0xC, 0xD, 0xE
RTF_HOST = 0x4
_RT_MSGHDR = struct.Struct("=HBBH2xi")      # msglen, version, type, index, flags


class RouteSocketFeed(_SocketFeed):
    """macOS: a PF_ROUTE socket (the standard library's AF_ROUTE)."""

    def _open_socket(self) -> socket.socket:
        return socket.socket(socket.AF_ROUTE, socket.SOCK_RAW, socket.AF_UNSPEC)

    def _relevant(self, message: bytes) -> bool:
        if len(message) < 4:
            return False
        kind = message[3]
        if kind in (RTM_NEWADDR_BSD, RTM_DELADDR_BSD, RTM_IFINFO):
            return True
        if kind in (RTM_ADD, RTM_DELETE, RTM_CHANGE) and len(message) >= _RT_MSGHDR.size:
            return not _RT_MSGHDR.unpack_from(message)[4] & RTF_HOST
        return False


class WindowsFeed:
    """Windows: NotifyAddrChange and NotifyRouteChange (iphlpapi, IPv4),
    overlapped, on a thread of their own beside a stop event — the launcher's
    loop is a proactor, which reads no socket by readiness. Each signal is
    re-armed before the loop is told. `api`: a test's stand-in for the calls
    into iphlpapi and kernel32."""

    def __init__(self, api=None):
        self._api = api
        self._stop = None
        self._thread: Optional[threading.Thread] = None

    def open(self, loop: asyncio.AbstractEventLoop, news: Callable[[], None]) -> None:
        api = self._api = self._api or _WindowsApi()
        stop = api.event(manual=True)
        armed, failed = threading.Event(), []

        def watch() -> None:
            # Each request is this thread's from its arming to its end: the
            # kernel writes into its OVERLAPPED until it completes, so one
            # cancelled is waited for before its memory and event go
            arms = (api.notify_addr_change, api.notify_route_change)
            watches, pending = [], set()
            try:
                try:
                    for i, arm in enumerate(arms):
                        watches.append(api.overlapped())
                        arm(watches[i])
                        pending.add(i)
                except OSError as e:
                    failed.append(e)
                    return
                finally:
                    armed.set()
                while True:
                    which = api.wait_any([stop] + [ov.hEvent for ov in watches])
                    if which == 0:
                        return
                    pending.discard(which - 1)
                    arms[which - 1](watches[which - 1])
                    pending.add(which - 1)
                    loop.call_soon_threadsafe(news)
            except OSError as e:
                logger.warning("LAN address: Windows stopped telling address changes (%s) — "
                               "the router's mapping is checked at each renewal only", e)
            except RuntimeError:        # the loop closed while a stop was on its way
                pass
            finally:
                for i, ov in enumerate(watches):
                    if i in pending:
                        api.cancel(ov)
                        if not api.wait_one(ov.hEvent, CANCEL_WAIT_MS):
                            _UNFINISHED.append(ov)
                            logger.warning("LAN address: a cancelled change request did not end — "
                                           "its memory is kept for the process's life")
                            continue
                    api.close(ov.hEvent)
        self._thread = threading.Thread(target=watch, name="lan-address-watch", daemon=True)
        self._thread.start()
        armed.wait()
        self._stop = stop
        if failed:
            self.close()
            raise failed[0]

    def close(self) -> None:
        if self._stop is None:
            return
        self._api.set(self._stop)
        self._thread.join()
        self._api.close(self._stop)
        self._stop = None


# A cancelled request completes on its own time; one that has not within
# this long is never freed (WindowsFeed), the one safe end for memory the
# kernel may still write
CANCEL_WAIT_MS = 5000
_UNFINISHED: list = []


class _WindowsApi:
    """The calls into iphlpapi and kernel32 the feed makes, through ctypes."""

    ERROR_IO_PENDING = 997
    INFINITE = 0xFFFFFFFF
    WAIT_FAILED = 0xFFFFFFFF

    def __init__(self):
        import ctypes
        from ctypes import wintypes

        class Overlapped(ctypes.Structure):
            _fields_ = [("Internal", ctypes.c_void_p), ("InternalHigh", ctypes.c_void_p),
                        ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD),
                        ("hEvent", wintypes.HANDLE)]

        self._ctypes, self._wintypes, self._Overlapped = ctypes, wintypes, Overlapped
        iphlpapi = self._iphlpapi = ctypes.WinDLL("iphlpapi", use_last_error=True)
        kernel32 = self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        for fn in (iphlpapi.NotifyAddrChange, iphlpapi.NotifyRouteChange):
            fn.argtypes = [ctypes.POINTER(wintypes.HANDLE), ctypes.POINTER(Overlapped)]
            fn.restype = wintypes.DWORD
        iphlpapi.CancelIPChangeNotify.argtypes = [ctypes.POINTER(Overlapped)]
        iphlpapi.CancelIPChangeNotify.restype = wintypes.BOOL
        kernel32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateEventW.restype = wintypes.HANDLE
        for fn in (kernel32.SetEvent, kernel32.CloseHandle):
            fn.argtypes = [wintypes.HANDLE]
            fn.restype = wintypes.BOOL
        kernel32.WaitForMultipleObjects.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE),
                                                    wintypes.BOOL, wintypes.DWORD]
        kernel32.WaitForMultipleObjects.restype = wintypes.DWORD
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD

    def event(self, manual: bool = False):
        handle = self._kernel32.CreateEventW(None, manual, False, None)
        if not handle:
            raise OSError(self._ctypes.get_last_error(), "CreateEventW failed")
        return handle

    def overlapped(self):
        ov = self._Overlapped()
        ov.hEvent = self.event()
        return ov

    def _arm(self, fn, ov) -> None:
        # The handle it gives is for GetOverlappedResult alone, never closed
        # (iphlpapi's own word); the event in `ov` is what is waited on
        handle = self._wintypes.HANDLE()
        result = fn(self._ctypes.byref(handle), self._ctypes.byref(ov))
        if result not in (0, self.ERROR_IO_PENDING):
            raise OSError(result, f"{fn.__name__} failed")

    def notify_addr_change(self, ov) -> None:
        self._arm(self._iphlpapi.NotifyAddrChange, ov)

    def notify_route_change(self, ov) -> None:
        self._arm(self._iphlpapi.NotifyRouteChange, ov)

    def wait_any(self, handles) -> int:
        array = (self._wintypes.HANDLE * len(handles))(*handles)
        which = self._kernel32.WaitForMultipleObjects(len(handles), array, False, self.INFINITE)
        if which == self.WAIT_FAILED:
            raise OSError(self._ctypes.get_last_error(), "WaitForMultipleObjects failed")
        return which

    def cancel(self, ov) -> None:
        self._iphlpapi.CancelIPChangeNotify(self._ctypes.byref(ov))

    def wait_one(self, handle, ms: int) -> bool:
        return self._kernel32.WaitForSingleObject(handle, ms) == 0

    def set(self, handle) -> None:
        self._kernel32.SetEvent(handle)

    def close(self, handle) -> None:
        self._kernel32.CloseHandle(handle)


def platform_feed():
    """This system's word of address and route changes, None where it has none
    the node knows (the renewal's check of the address is then all there is)."""
    if sys.platform.startswith("linux"):
        return NetlinkFeed()
    if sys.platform == "darwin":
        return RouteSocketFeed()
    if sys.platform == "win32":
        return WindowsFeed()
    return None


# -- the watch -------------------------------------------------------------------------

class AddressWatch:
    """Tells `on_moved(old, new)` when the address the default route leaves
    from moves — `new` None while there is no default route, and the next
    route after one is a move again, even to the address before: what was
    set up then may have lapsed meanwhile. One telling at a time: news that
    comes during one is read once it returns. `on_open(address)`: told once,
    before any move, the address the watch starts from — for a listener whose
    own work read one before the system was heard."""

    def __init__(self, on_moved: Callable[[Optional[str], Optional[str]], Awaitable[None]], *,
                 on_open: Optional[Callable[[Optional[str]], Awaitable[None]]] = None,
                 feed=None, source: Callable[[], Optional[str]] = default_source):
        self._on_moved = on_moved
        self._on_open = on_open
        self._feed = feed
        self._source = source
        self.address: Optional[str] = None

    async def run(self) -> None:
        feed = self._feed or platform_feed()
        if feed is None:
            logger.info("LAN address: this system says nothing of its address changes — "
                        "the router's mapping is checked at each renewal only")
            return
        news = asyncio.Event()
        try:
            feed.open(asyncio.get_running_loop(), news.set)
        except OSError as e:
            logger.warning("LAN address: the system's word of address changes cannot be heard (%s) — "
                           "the router's mapping is checked at each renewal only", e)
            return
        # Read once the feed hears: a change between the two is news
        self.address = self._source()
        logger.info("LAN address: %s, followed as it moves", self.address or "none (no default route)")
        try:
            if self._on_open is not None:
                await self._on_open(self.address)
            while True:
                await news.wait()
                news.clear()
                now = self._source()
                if now == self.address:
                    continue
                old, self.address = self.address, now
                logger.info("LAN address moved: %s -> %s", old or "none", now or "none (no default route)")
                try:
                    await self._on_moved(old, now)
                except Exception:
                    logger.error("LAN address: following the move to %s failed", now, exc_info=True)
        finally:
            feed.close()
