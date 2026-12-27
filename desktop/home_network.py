"""How another device at home reaches this computer: its own addresses, the
one of them the home network knows it by, and what kind of network Windows
calls that one, which its firewall's rules go by (windows_firewall).

The launcher draws its code from `reach` and draws it again when `watch` says
that a network or the firewall changed; the page's "Add a device" and `python
-m pairing` list the same addresses (backend/device_links)."""

import ipaddress
import logging
import socket
import sys
import threading
from typing import Callable, Dict, List, NamedTuple, Optional

from desktop import windows_firewall
from desktop.machine_tier import container_bridge, home_address

logger = logging.getLogger(__name__)

TAILNET_RANGE = ipaddress.ip_network("100.64.0.0/10")


class Own(NamedTuple):
    address: str
    kind: str               # "lan" | "tailnet"
    interface: str
    netmask: Optional[str]


class Reach(NamedTuple):
    """The home network's side of the launcher's window."""
    address: Optional[str]          # None: this computer is on no network
    network: Optional[str] = None   # what Windows calls that network: windows_firewall's PUBLIC, PRIVATE, DOMAIN


def own_addresses() -> List[Own]:
    """Each IPv4 address of this machine another device could reach it at: a
    private one, or a tailnet's."""
    import psutil
    found: Dict[str, Own] = {}
    for interface, addrs in psutil.net_if_addrs().items():
        if container_bridge(interface):
            continue                         # Docker's own bridge on a host-networked node
        for a in addrs:
            if a.family != socket.AF_INET:
                continue
            addr = ipaddress.ip_address(a.address)
            if addr.is_loopback or addr.is_link_local or addr.is_unspecified:
                continue
            if addr in TAILNET_RANGE:
                if interface.lower().startswith("tailscale"):
                    found[a.address] = Own(a.address, "tailnet", interface, a.netmask)
            elif home_address(a.address):
                found[a.address] = Own(a.address, "lan", interface, a.netmask)
    return sorted(found.values(), key=lambda own: (own.kind, own.address))


def _outward_address() -> Optional[str]:
    """The address this machine speaks to the internet from: the default
    route's, which a VPN takes for its tunnel."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        return None


def _behind(own: Own, gateways: List[str]) -> bool:
    if not own.netmask:
        return False
    network = ipaddress.ip_network(f"{own.address}/{own.netmask}", strict=False)
    return any(ipaddress.ip_address(g) in network for g in gateways)


def home_own() -> Optional[Own]:
    """The address of the home network. The network card keeps its router as
    a default gateway while a VPN is on; a tunnel and a virtual machine's
    network have none in their own subnet. Of several (a cable and a Wi-Fi),
    and where no gateway tells, the one the machine speaks to the internet
    from."""
    from desktop.p2p.pcp import default_gateways_v4
    lan = [own for own in own_addresses() if own.kind == "lan"]
    routed = [own for own in lan if _behind(own, default_gateways_v4())] if len(lan) > 1 else lan
    outward = _outward_address()
    among = routed or lan
    return next((own for own in among if own.address == outward), among[0] if among else None)


def reach() -> Reach:
    own = home_own()
    if own is None:
        # A network that gives out public addresses (a campus): no home's, yet the way in
        return Reach(_outward_address())
    return Reach(own.address, _windows_calls(own.interface) if sys.platform == "win32" else None)


def _windows_calls(interface: str) -> Optional[str]:
    """Windows' category of the network `interface` is on."""
    try:
        with _NetworkList() as networks:
            return networks.category(interface)
    except OSError as e:
        logger.warning("Windows' word on the network %s could not be read: %r", interface, e)
        return None


# NLM_NETWORK_CATEGORY
_CATEGORIES = {0: windows_firewall.PUBLIC, 1: windows_firewall.PRIVATE, 2: windows_firewall.DOMAIN}


class _NetworkList:
    """Windows' Network List Manager, by COM in this process: a hidden
    PowerShell started by a program without a window is what an antivirus
    stops. A method is called by its place in its interface's table: 0–2 are
    IUnknown's, 3–6 IDispatch's where the interface has it."""

    _MANAGER = "{DCB00000-570F-4A9B-8D69-199FDBA5723B}"
    _EVENTS = "{DCB00004-570F-4A9B-8D69-199FDBA5723B}"
    _CONNECTION_POINTS = "{B196B284-BAB4-101A-B69C-00AA00341D07}"
    _UNKNOWN = "{00000000-0000-0000-C000-000000000046}"

    def __enter__(self) -> "_NetworkList":
        import ctypes
        self._c = ctypes
        self._ole32 = ctypes.OleDLL("ole32")
        self._held = []
        self._ole32.CoInitializeEx(None, 0)                            # COINIT_MULTITHREADED
        try:
            self._manager = self._new(self._ole32.CoCreateInstance, self._guid("{DCB00C01-570F-4A9B-8D69-199FDBA5723B}"),
                                      None, 0x17, self._guid(self._MANAGER))
        except OSError:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_) -> None:
        for obj in reversed(self._held):
            self._method(obj, 2, self._c.c_ulong)(obj)                 # Release
        self._ole32.CoUninitialize()

    def _guid(self, text: str):
        out = (self._c.c_ubyte * 16)()
        self._ole32.CLSIDFromString(self._c.c_wchar_p(text), out)
        return out

    def _method(self, obj, place: int, answer=None, args: int = 0):
        c = self._c
        table = c.cast(obj, c.POINTER(c.POINTER(c.c_void_p))).contents
        return c.WINFUNCTYPE(answer or c.HRESULT, c.c_void_p, *[c.c_void_p] * args)(table[place])

    def _call(self, obj, place: int, *args) -> None:
        self._method(obj, place, args=len(args))(obj, *args)

    def _new(self, make, *args):
        """The interface pointer `make` gives out as its last argument, kept
        until the end."""
        out = self._c.c_void_p()
        make(*args, self._c.byref(out))
        if out:
            self._held.append(out)
        return out

    def _of(self, obj, place: int, *args):
        return self._new(lambda *a: self._call(obj, place, *a), *args)

    def category(self, interface: str) -> Optional[str]:
        c = self._c
        connections = self._of(self._manager, 9)                       # GetNetworkConnections
        fetched = c.c_ulong()
        while connection := self._new(lambda out: self._call(connections, 8, 1, out, c.byref(fetched))):     # Next
            adapter, category = (c.c_ubyte * 16)(), c.c_int()
            self._call(connection, 12, adapter)                        # GetAdapterId
            if self._adapter_name(adapter) == interface:
                self._call(self._of(connection, 7), 18, c.byref(category))      # GetNetwork, GetCategory
                return _CATEGORIES.get(category.value)
        return None

    def _adapter_name(self, adapter) -> Optional[str]:
        """The interface's name, as psutil gives it, by the adapter's id."""
        import winreg
        text = self._c.create_unicode_buffer(39)
        self._c.WinDLL("ole32").StringFromGUID2(adapter, text, 39)
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Network"
                                rf"\{{4D36E972-E325-11CE-BFC1-08002BE10318}}\{text.value}\Connection") as key:
                return winreg.QueryValueEx(key, "Name")[0]
        except FileNotFoundError:
            return None

    def tell(self, on_event: Callable[[], None]) -> None:
        """`on_event` at each network that comes, goes or changes, its
        category too, from COM's own threads for as long as this is open: an
        object of ours with INetworkEvents' table, which only sets the word."""
        c = self._c
        known = [bytes(self._guid(self._UNKNOWN)), bytes(self._guid(self._EVENTS))]
        query = c.WINFUNCTYPE(c.c_long, c.c_void_p, c.c_void_p, c.POINTER(c.c_void_p))
        count = c.WINFUNCTYPE(c.c_ulong, c.c_void_p)
        event = c.WINFUNCTYPE(c.c_long, c.c_void_p, c.c_void_p, c.c_void_p)

        def query_interface(this, wanted, out):
            taken = c.string_at(wanted, 16) in known
            out[0] = this if taken else None
            return 0 if taken else -2147467262                         # E_NOINTERFACE

        def happened(this, network, what):
            on_event()
            return 0

        self._table = [query(query_interface), count(lambda this: 1), count(lambda this: 1),
                       *(event(happened) for _ in range(4))]
        self._rows = (c.c_void_p * 7)(*[c.cast(f, c.c_void_p) for f in self._table])
        self._sink = c.c_void_p(c.addressof(self._rows))
        container = self._of(self._manager, 0, self._guid(self._CONNECTION_POINTS))
        point = self._of(container, 4, self._guid(self._EVENTS))       # FindConnectionPoint
        self._call(point, 5, c.byref(self._sink), c.byref(c.c_ulong()))         # Advise


def watch(on_change: Callable[[], None]) -> None:
    """`on_change` once at the start and after each change of this machine's
    networks, and of Windows' firewall, the system tells of, on a thread of
    its own: Windows' and macOS' event. Elsewhere nothing tells, and nothing
    is asked."""
    wait = {"win32": _watch_windows, "darwin": _watch_macos}.get(sys.platform)
    if wait is None:
        return

    def run():
        try:
            wait(on_change)
        except OSError as e:
            logger.warning("Changes of the network are not heard: %r", e)

    threading.Thread(target=run, daemon=True, name="home-network").start()


def _watch_windows(on_change: Callable[[], None]) -> None:
    """Three words of Windows': an address came or went, the Network List
    Manager's, which a network's category changes with, and the firewall's
    key's, for its rules, which the answer to Windows' own question changes,
    and its switches. The first and the last are asked for again before the
    state is read, so a change during the reading is heard too."""
    import ctypes
    import winreg
    from ctypes import wintypes

    class OVERLAPPED(ctypes.Structure):
        _fields_ = [("Internal", ctypes.c_void_p), ("InternalHigh", ctypes.c_void_p),
                    ("Pointer", ctypes.c_void_p), ("hEvent", wintypes.HANDLE)]

    kernel32, iphlpapi = ctypes.WinDLL("kernel32", use_last_error=True), ctypes.WinDLL("iphlpapi")
    advapi32 = ctypes.WinDLL("advapi32")
    kernel32.CreateEventW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR)
    kernel32.CreateEventW.restype = wintypes.HANDLE
    kernel32.SetEvent.argtypes = (wintypes.HANDLE,)
    kernel32.WaitForMultipleObjects.argtypes = (wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE), wintypes.BOOL,
                                                wintypes.DWORD)
    kernel32.WaitForMultipleObjects.restype = wintypes.DWORD
    iphlpapi.NotifyAddrChange.argtypes = (ctypes.POINTER(wintypes.HANDLE), ctypes.POINTER(OVERLAPPED))
    iphlpapi.NotifyAddrChange.restype = wintypes.DWORD
    advapi32.RegNotifyChangeKeyValue.argtypes = (wintypes.HKEY, wintypes.BOOL, wintypes.DWORD, wintypes.HANDLE,
                                                 wintypes.BOOL)
    advapi32.RegNotifyChangeKeyValue.restype = wintypes.LONG

    # Reset by the wait that hears it. One event for the networks' two words
    # and one for the firewall's, which has to be asked for anew once it was
    # heard and never before
    events = (wintypes.HANDLE * 2)(*(kernel32.CreateEventW(None, False, False, None) for _ in range(2)))
    if not all(events):
        raise ctypes.WinError(ctypes.get_last_error())
    changed, ruled = events
    asked = OVERLAPPED(hEvent=changed)

    # The key above the rules': one deleted and made anew is heard as well
    with (winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, windows_firewall.POLICY_KEY) as policy,
          _NetworkList() as networks):
        networks.tell(lambda: kernel32.SetEvent(changed))
        pending = listening = False
        while True:
            # Internal is the request's own state: 259 (STATUS_PENDING) until an address changed
            if not pending or asked.Internal != 259:
                answer = iphlpapi.NotifyAddrChange(ctypes.byref(wintypes.HANDLE()), ctypes.byref(asked))
                if answer != 997:                                      # ERROR_IO_PENDING
                    raise ctypes.WinError(answer)
                pending = True
            if not listening:
                answer = advapi32.RegNotifyChangeKeyValue(policy.handle, True, 1 | 4, ruled, True)  # a key, a value
                if answer:
                    raise ctypes.WinError(answer)
            on_change()
            heard = kernel32.WaitForMultipleObjects(2, events, False, 0xFFFFFFFF)               # INFINITE
            if heard > 1:
                raise ctypes.WinError(ctypes.get_last_error())
            listening = heard == 0


def _watch_macos(on_change: Callable[[], None]) -> None:
    """The kernel's routing socket: an address given to an interface, or
    taken from it."""
    with socket.socket(socket.AF_ROUTE, socket.SOCK_RAW, 0) as kernel:
        on_change()
        while True:
            message = kernel.recv(2048)
            if len(message) > 3 and message[3] in (0x0C, 0x0D):         # RTM_NEWADDR, RTM_DELADDR
                on_change()
