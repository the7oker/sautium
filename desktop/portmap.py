"""Open a port on the router from the command line (Windows / macOS / Linux).

    python -m desktop.portmap status
    python -m desktop.portmap map 8801 --keep
    python -m desktop.portmap list
    python -m desktop.portmap unmap 27846

Why this exists: a Sautium node in Docker cannot map its own port. UPnP
discovery is SSDP multicast, which does not survive the container's bridge
network (nor, on Windows, the WSL VM behind it), so the mapping has to be
requested from the host — that is what this does.

A mapping is asked for the node's own lease (LEASE_DURATION, ten minutes)
and never for good: a permanent mapping outlives the command, and once this
machine's LAN address moves it leads to whoever holds the address next
(B-475). So it lapses unless `--keep` holds it: that runs the node's own
keeper (UPnPService) in the foreground — renewed at RENEW_RATIO, and moved
with this machine's address as the system says it moves (AddressWatch):
the old mapping removed where the router lets the new address remove it,
the same external port asked for again, and no other. The mapping lives
only while the keeper runs.

SAFETY: only the peer surface may face the internet (the Security Posture
section in CLAUDE.md). A TCP port is mapped only when it answers /health
over TLS saying `sautium-peer`; the Web UI, the media proxy and the DLNA
event listener are plain HTTP and LAN-only, so they never pass, and nor
does a port with nothing behind it yet — start the node, then map. A UDP
mapping is never the LAN beacon's port.
"""

import argparse
import asyncio
import logging
import socket
import sys

from desktop.p2p.lan_address import AddressWatch
from desktop.p2p.lan_discovery import LAN_DISCOVERY_PORT
from desktop.p2p.upnp_service import (
    HAS_UPNP, LEASE_DURATION, RENEW_RATIO, PermanentOnly, UPnPService, add_mapping, answers_as_peer_surface,
    discover_igd, held_elsewhere, lan_address, list_mappings,
)


def _igd_or_exit():
    if not HAS_UPNP:
        sys.exit("miniupnpc is not installed - run: pip install miniupnpc")
    u = discover_igd()
    if u is None:
        sys.exit("No UPnP router found. Check that UPnP is enabled on the "
                 "router, and that this machine is on the same network.")
    return u


def _port_is_listening(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(2)
        return s.connect_ex((host, port)) == 0


def cmd_status(args) -> None:
    u = _igd_or_exit()
    print(f"router          : UPnP available")
    print(f"external ip     : {u.externalipaddress()}")
    here = lan_address(u)
    print(f"this machine    : {here}")
    mine = [m for m in list_mappings(u) if m["internal_host"] == here]
    print(f"mappings (mine) : {len(mine)}")
    for m in mine:
        print(f"  {m['external']}/{m['protocol']} -> {m['internal_port']}"
              f"  {m['description']}")


def cmd_list(args) -> None:
    u = _igd_or_exit()
    rows = list_mappings(u)
    if not rows:
        print("no port mappings on the router")
        return
    print(f"{'EXT':>6} {'PROTO':<5} {'-> INTERNAL':<24} DESCRIPTION")
    for m in rows:
        target = f"{m['internal_host']}:{m['internal_port']}"
        print(f"{m['external']:>6} {m['protocol']:<5} {target:<24} "
              f"{m['description']}")


def cmd_map(args) -> None:
    port = args.port
    external = args.external or port
    proto = "UDP" if args.udp else "TCP"

    if proto == "TCP" and not answers_as_peer_surface(port):
        sys.exit(
            f"Refusing to map {port}: it does not answer as the peer surface "
            f"(HTTPS /health saying sautium-peer). Only the peer surface may "
            f"face the internet - never the Web UI, the media proxy or the "
            f"DLNA event port. Start the node, then map its peer port (8801 "
            f"on Docker).")
    if proto == "UDP" and port == LAN_DISCOVERY_PORT:
        sys.exit(f"Refusing to map {port}/UDP: it is the LAN beacon's port, "
                 f"which stays on the LAN.")

    if getattr(args, "pcp", False):
        from desktop.p2p import pcp as pcp_mod
        gw = pcp_mod.default_gateway_v4()
        if not gw:
            sys.exit("No default gateway found for PCP.")
        proto_num = pcp_mod.PROTO_UDP if args.udp else pcp_mod.PROTO_TCP
        res = pcp_mod.map_port(gw, port, protocol=proto_num, external_port=external,
                               lifetime=pcp_mod.DEFAULT_LIFETIME)
        if res is None:
            sys.exit(f"No PCP server on {gw}:5351.")
        if not res.success:
            sys.exit(f"PCP server refused: {res.result_name}")
        print(f"mapped {res.external_ip}:{res.external_port}/{proto} -> "
              f":{port} via PCP, lifetime {res.lifetime}s")
        print(f"nonce (needed to unmap early): {res.nonce.hex()}")
        return

    u = _igd_or_exit()
    held = held_elsewhere(u, external, port, proto)
    if held is not None:
        sys.exit(f"{external}/{proto} on the router leads to {held[0]}:{held[1]} - it is "
                 f"not this port's to take. Choose another with --external, or remove "
                 f"that mapping first.")
    try:
        if not add_mapping(u, external, port, proto, LEASE_DURATION, args.name):
            sys.exit(f"Router refused to map {external}/{proto}.")
    except PermanentOnly:
        sys.exit(f"Router maps {external}/{proto} only for good (UPnP error 725), "
                 f"not for the {LEASE_DURATION}s asked - nothing mapped.")

    here = lan_address(u)
    print(f"mapped {u.externalipaddress()}:{external}/{proto} -> "
          f"{here}:{port}")

    # A router mapping is only half the path: the port must also answer on
    # this machine's LAN address. A published Docker port that listens
    # IPv6-only (Docker Desktop does this) passes a loopback check and still
    # refuses every LAN and internet connection.
    if proto == "TCP" and not _port_is_listening(port, here):
        print(f"warning: {here}:{port} does not accept IPv4 connections, "
              f"so the mapping cannot work yet")
        if sys.platform == "win32":
            print(f"         on Windows a published Docker port is often "
                  f"IPv6-only; it needs (as admin):")
            print(f"           netsh interface portproxy add v4tov4 "
                  f"listenaddress=0.0.0.0 listenport={port} "
                  f"connectaddress=<WSL-IP> connectport={port}")
            print(f"           netsh advfirewall firewall add rule "
                  f'name="Sautium P2P (TCP {port})" dir=in action=allow '
                  f"protocol=TCP localport={port} profile=any")
    if not args.keep:
        print(f"lease: {LEASE_DURATION}s - it lapses then. Re-run this command before it does, "
              f"or use --keep to hold it open and follow this machine's address as it moves.")
        return
    print(f"lease: {LEASE_DURATION}s, renewed every {int(LEASE_DURATION * RENEW_RATIO)}s and moved with "
          f"this machine's address as it moves (Ctrl-C to stop)")
    try:
        asyncio.run(_keep(u, port, external, proto, args.name))
    except KeyboardInterrupt:
        print(f"\nstopped renewing (the mapping lapses within {LEASE_DURATION}s)")


async def _keep(u, port: int, external: int, proto: str, name: str) -> None:
    """--keep: the mapping just made, held by the node's own keeper — the
    same external port alone (declared), a TCP one only while the port
    answers as the peer surface (asked before every map, as a node asks
    it), and followed as this machine's address moves. What it does is
    said in the keeper's own lines."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    keeper = UPnPService(ports=[port], declared=lambda: external, protocol=proto, description=name,
                         gate=(lambda: answers_as_peer_surface(port)) if proto == "TCP" else None)

    async def moved(old, new):
        if new is None:
            keeper.route_lost()
        else:
            keeper.address_moved()
    keeper.will_keep()
    watch = asyncio.create_task(AddressWatch(moved).run())
    try:
        await asyncio.to_thread(keeper.open_ports, u)
        await keeper.keep_mapped(port, lambda ext: None)
    finally:
        watch.cancel()


def cmd_unmap(args) -> None:
    u = _igd_or_exit()
    proto = "UDP" if args.udp else "TCP"
    try:
        ok = u.deleteportmapping(args.port, proto)
    except Exception:
        ok = False
    print(f"removed {args.port}/{proto}" if ok
          else f"no mapping for {args.port}/{proto} (already gone?)")


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(
        prog="python -m desktop.portmap",
        description="Open/close ports on the router via UPnP.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="router, external IP, this machine's maps"
                   ).set_defaults(func=cmd_status)
    sub.add_parser("list", help="every mapping the router holds"
                   ).set_defaults(func=cmd_list)

    m = sub.add_parser("map", help="open a port")
    # --keep holds a UPnP mapping (the node's keeper); PCP's is asked once
    how = m.add_mutually_exclusive_group()
    how.add_argument("--pcp", action="store_true",
                     help="use PCP (RFC 6887) instead of UPnP — works where "
                          "SSDP is filtered, and is the protocol that will "
                          "open IPv6 pinholes once a v6 gateway exists")
    m.add_argument("port", type=int, help="local port to expose")
    m.add_argument("--external", type=int,
                   help="external port (default: same as local)")
    m.add_argument("--udp", action="store_true", help="map UDP instead of TCP")
    m.add_argument("--name", default="", help="description shown on the router")
    how.add_argument("--keep", action="store_true",
                     help="stay running: renew the lease and follow this "
                          "machine's address as it moves")
    m.set_defaults(func=cmd_map)

    un = sub.add_parser("unmap", help="remove a mapping")
    un.add_argument("port", type=int)
    un.add_argument("--udp", action="store_true")
    un.set_defaults(func=cmd_unmap)

    args = ap.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
