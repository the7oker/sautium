"""Which of this machine's addresses the launcher's code carries
(desktop/home_network, FIRST-HOUR-1): the home network's while a VPN holds the
default route, never a virtual machine's network. The page's "Add a device"
lists them all, from the same reading (tests/test_add_device.py)."""

import socket
import subprocess
import types

import pytest

psutil = pytest.importorskip("psutil")

from desktop import home_network  # noqa: E402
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
    assert home_network.reach() == home_network.Reach(None, False)
    machine(outward="203.0.113.9")
    assert home_network.reach() == home_network.Reach("203.0.113.9", False)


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
