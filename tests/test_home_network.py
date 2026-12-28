"""Which of this machine's addresses the launcher's code carries
(desktop/home_network, FIRST-HOUR-1): the home network's while a VPN holds the
default route, never a virtual machine's network. The page's "Add a device"
lists them all, from the same reading (tests/test_add_device.py)."""

import ctypes
import socket
import subprocess
import sys
import types

import pytest

psutil = pytest.importorskip("psutil")

from desktop import home_network, windows_firewall  # noqa: E402
from desktop.p2p import pcp  # noqa: E402

CABLE = ("Ethernet", "192.168.1.20", "255.255.255.0")
WIFI = ("Wi-Fi", "192.168.1.31", "255.255.255.0")
WIREGUARD = ("ProtonVPN", "10.2.0.2", "255.255.255.255")
TAP = ("Local Area Connection", "10.8.0.6", "255.255.255.0")
VIRTUALBOX = ("Ethernet 2", "192.168.56.1", "255.255.255.0")
HYPERV = ("vEthernet (WSL (Hyper-V firewall))", "172.20.0.1", "255.255.240.0")


@pytest.fixture
def machine(monkeypatch):
    def made(*interfaces, gateways=(), outward=None):
        monkeypatch.setattr(psutil, "net_if_addrs", lambda: {
            name: [types.SimpleNamespace(family=socket.AF_INET, address=address, netmask=netmask)]
            for name, address, netmask in interfaces})
        monkeypatch.setattr(pcp, "default_gateways_v4", lambda: list(gateways))
        monkeypatch.setattr(home_network, "_outward_address", lambda: outward)
        return home_network.home_own()
    return made


@pytest.mark.parametrize("tunnel", [WIREGUARD, TAP])
def test_a_vpn_that_took_the_default_route_does_not_take_the_code(machine, tunnel):
    own = machine(CABLE, tunnel, HYPERV, gateways=["192.168.1.1"], outward=tunnel[1])
    assert (own.address, own.interface) == ("192.168.1.20", "Ethernet")


def test_a_virtual_machines_network_is_not_the_home_network(machine):
    assert machine(VIRTUALBOX, WIFI, WIREGUARD, gateways=["192.168.1.1"], outward=WIREGUARD[1]).address == WIFI[1]


def test_of_a_cable_and_a_wifi_the_one_the_machine_speaks_from(machine):
    assert machine(CABLE, WIFI, gateways=["192.168.1.1"], outward=WIFI[1]).address == WIFI[1]


def test_where_no_router_answers_for_any_address_one_is_still_drawn(machine):
    """A Wi-Fi just joined: its address is there before its route."""
    assert machine(CABLE, VIRTUALBOX).address == CABLE[1]
    assert machine(CABLE, VIRTUALBOX, outward=VIRTUALBOX[1]).address == VIRTUALBOX[1]


def test_no_network_is_no_address_and_a_public_one_is_still_the_way_in(machine):
    assert machine() is None
    assert home_network.reach() == home_network.Reach(None, None)
    machine(outward="203.0.113.9")
    assert home_network.reach() == home_network.Reach("203.0.113.9", None)


@pytest.mark.parametrize("platform, printed, routers", [
    ("win32", """
Network Destination        Netmask          Gateway       Interface  Metric
          0.0.0.0          0.0.0.0         On-link          10.2.0.2      0
          0.0.0.0          0.0.0.0      192.168.1.1     192.168.1.20     35
          0.0.0.0        128.0.0.0         10.8.0.1         10.8.0.6    281
""", ["192.168.1.1"]),
    ("darwin", """
Destination        Gateway            Flags               Netif Expire
default            link#21            UCSg                utun4
default            192.168.1.1        UGScIg                en0
127                127.0.0.1          UCS                   lo0
""", ["192.168.1.1"]),
    ("linux", "default dev wg0 scope link\ndefault via 192.168.1.1 dev eth0 proto dhcp metric 100\n",
     ["192.168.1.1"]),
])
def test_the_routers_of_the_default_routes_without_a_tunnels(monkeypatch, platform, printed, routers):
    monkeypatch.setattr(pcp.sys, "platform", platform)
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0, raising=False)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: types.SimpleNamespace(stdout=printed))
    assert pcp.default_gateways_v4() == routers
    assert pcp.default_gateway_v4() == routers[0]


# ---------------------------------------------------------------- Windows' words

class Networks(home_network._NetworkList):
    """The Network List Manager's answers without its COM: `here` is the
    category of each interface's network."""
    here: dict = {}

    def __enter__(self):
        self._c, self._manager = ctypes, None
        self._left = list(self.here)
        return self

    def __exit__(self, *_):
        pass

    def tell(self, on_event):
        pass

    def _of(self, obj, place, *args):
        return obj

    def _new(self, make, *args):
        self._at = self._left.pop(0) if self._left else None
        return self._at

    def _call(self, obj, place, *args):
        if place == 18:
            args[0]._obj.value = self.here[obj]

    def _adapter_name(self, adapter):
        return self._at


@pytest.mark.parametrize("category, network", [
    (0, windows_firewall.PUBLIC), (1, windows_firewall.PRIVATE), (2, windows_firewall.DOMAIN), (7, None)])
def test_the_network_of_the_codes_own_address_is_named_as_windows_calls_it(machine, monkeypatch, category, network):
    monkeypatch.setattr(home_network, "_NetworkList", Networks)
    monkeypatch.setattr(Networks, "here", {HYPERV[0]: 0 if category else 1, CABLE[0]: category})
    monkeypatch.setattr(home_network.sys, "platform", "win32")
    machine(CABLE, HYPERV, gateways=["192.168.1.1"], outward=CABLE[1])
    assert home_network.reach() == home_network.Reach(CABLE[1], network)
    monkeypatch.setattr(Networks, "here", {HYPERV[0]: 1})
    assert home_network.reach() == home_network.Reach(CABLE[1], None)


def test_a_network_list_that_does_not_answer_is_no_kind_of_network(machine, monkeypatch):
    def refuse():
        raise OSError("no such class")
    monkeypatch.setattr(home_network, "_NetworkList", refuse)
    monkeypatch.setattr(home_network.sys, "platform", "win32")
    machine(CABLE, gateways=["192.168.1.1"], outward=CABLE[1])
    assert home_network.reach() == home_network.Reach(CABLE[1], None)


def test_windows_is_asked_for_each_of_its_words_anew_once_it_was_heard_and_never_before(monkeypatch):
    """A word asked for twice is told twice; one not asked for again is the
    last. Asked for before the state is read: a change meanwhile is heard."""
    done, addresses, key = [], [], types.SimpleNamespace(handle=5)
    heard = iter(["an address", "the network list", "the firewall", "the firewall", "an address", "nothing more"])

    def wait(count, events, every, ms):
        what = next(heard)
        if what == "an address":
            addresses[-1].Internal = 0
        return {"the firewall": 1, "nothing more": 0xFFFFFFFF}.get(what, 0)

    def addresses_asked(handle, asked):
        addresses.append(asked._obj)
        asked._obj.Internal = 259
        done.append("addresses")
        return 997

    def firewall_asked(handle, below, what, event, later):
        assert (handle, below, what, event, later) == (5, True, 1 | 4, 12, True)
        done.append("firewall")
        return 0

    class Open:
        def __init__(self, root, path):
            assert path == windows_firewall.POLICY_KEY

        def __enter__(self):
            return key

        def __exit__(self, *_):
            pass
    events = iter([11, 12])
    dll = types.SimpleNamespace(CreateEventW=lambda *a: next(events), SetEvent=lambda h: 1, WaitForMultipleObjects=wait,
                                NotifyAddrChange=addresses_asked, RegNotifyChangeKeyValue=firewall_asked)
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **kw: dll, raising=False)
    monkeypatch.setattr(ctypes, "WinError", lambda code: OSError(code, "Windows' error"), raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 6, raising=False)
    monkeypatch.setitem(sys.modules, "winreg", types.SimpleNamespace(HKEY_LOCAL_MACHINE=None, OpenKey=Open))
    monkeypatch.setattr(home_network, "_NetworkList", Networks)
    with pytest.raises(OSError):                        # the wait that failed ends it, and is said
        home_network._watch_windows(lambda: done.append("read"))
    assert done == ["addresses", "firewall", "read", "addresses", "read", "read", "firewall", "read", "firewall", "read",
                    "addresses", "read"]
