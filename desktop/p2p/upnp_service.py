"""
UPnP / NAT-PMP port mapping for Sautium.

Opens external ports on the router so this node is reachable from
the internet.  Uses miniupnpc (optional dependency).
"""

import asyncio
import http.client
import ipaddress
import json
import logging
import socket
import ssl
import threading
import time
import urllib.parse
import urllib.request
from typing import Callable, Optional, Tuple

from desktop.p2p.lan_address import default_source, source_toward

logger = logging.getLogger(__name__)

try:
    import miniupnpc
    HAS_UPNP = True
except ImportError:
    HAS_UPNP = False

# Ten minutes, renewed at three quarters (RENEW_RATIO). A mapping this node
# can no longer renew or remove — one to the address it left, on a router
# that lets only that address touch it (B-473) — keeps the port from it for
# at most this long; an hour until 2026-12-16 kept the master off the
# internet for most of one after its cable was pulled.
LEASE_DURATION = 600
RENEW_RATIO = 0.75


def _now() -> float:
    """The keeper's clock (monotonic); a test's to set without stopping every
    other clock of the process."""
    return time.monotonic()


class PermanentOnly(Exception):
    """The router maps a port only for good (UPnP error 725,
    OnlyPermanentLeasesSupported). This node never maps one so: a permanent
    mapping outlives the node, and the address it names outlives the node's
    own stay at it — after a move nothing ends it, and the router forwards
    the port to whoever holds that address next."""


class _Left:
    """What the router may still hold of this node's at an address it left:
    that address, the router (its external address and control URL), the
    mappings, the instant it left (`since`), and the instant past which none
    of them can be left — this node never maps for good, and stopped
    renewing them when it left, so a lease from then (LEASE_DURATION) is the
    most any has. After that a mapping to that address is never taken for
    this node's (`current`): never removed, never waited for — another
    device's, or one a router that ignores the lease asked kept, which only
    the router can end. `retried`: the one retry at a lease's end is spent."""

    def __init__(self, address: str, router: Optional[Tuple[str, str]], ports: list):
        self.address, self.router, self.ports = address, router, ports
        self.since = _now()
        self.until = self.since + LEASE_DURATION + 1
        self.retried = False

    @property
    def current(self) -> bool:
        return _now() < self.until


class Igd:
    """A router as discover_igd found it: miniupnpc's handle — its calls go
    through — and the address its control URL leads to (`router`; None where
    it names none that resolves)."""

    def __init__(self, handle, control_url: str):
        self._handle = handle
        self.control_url = control_url
        self.router = _router_address(urllib.parse.urlsplit(control_url or "").hostname)

    def __getattr__(self, name):
        return getattr(self._handle, name)


def _router_address(host: Optional[str]) -> Optional[str]:
    """The IPv4 address a control URL's host leads to: the host itself where
    it is one, else the name resolved — once, at discovery, as miniupnpc
    resolves it again for every request it sends there, so the node trusts
    nothing more than its own requests do. Until 2026-12-21 a name was
    never resolved, and lan_address fell back to discovery's lanaddr: a move
    the system did not say was renewed at the address of before on a router
    that maps any client (B-476)."""
    if not host:
        return None
    try:
        return ipaddress.ip_address(host).compressed
    except ValueError:
        pass
    try:
        return socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
    except (OSError, UnicodeError) as e:    # a name the IDNA codec refuses is UnicodeError
        logger.debug("UPnP: the router's control URL names %s, which does not resolve (%s) — the address "
                     "found at discovery stands in for this machine's toward it", host, e)
        return None


def discover_igd():
    """Find the router's IGD and return it ready (Igd), or None.

    Shared by the service and the `portmap` CLI — every UPnP operation
    starts here, and a router that answers SSDP is the precondition for
    all of them."""
    if not HAS_UPNP:
        return None
    try:
        u = miniupnpc.UPnP()
        u.discoverdelay = 2000
        if u.discover() == 0:
            return None
        return Igd(u, u.selectigd())
    except Exception as e:
        logger.info(f"UPnP discovery failed: {e}")
        return None


def lan_address(u) -> Optional[str]:
    """The address this machine speaks to the router from at this moment —
    the one a mapping must name: a router in secure mode (miniupnpd's
    default) maps a port only to the address that asks, and miniupnpc asks
    from whatever the routing table picks at each request. Where the default
    route leads to the router, as on every home network, it is the default
    route's interface address; where it leads elsewhere (a VPN's) only this
    one can be mapped. Read from the table at each call, never miniupnpc's
    lanaddr, the address of the moment of discovery: the master's renewal
    asked from its Wi-Fi's address for its cable's, which was gone, and was
    refused (B-473). lanaddr stands in only where the control URL names the
    router by a host name that does not resolve (Igd.router) — there a move
    the system did not say is followed once a renewal is refused. None where
    no route leads to the router."""
    router = getattr(u, "router", None)
    return source_toward(router) if router else u.lanaddr


def held_elsewhere(u, external: int, internal: int, protocol: str = "TCP",
                   here: Optional[str] = None) -> Optional[Tuple[str, int]]:
    """(LAN address, port) the router's mapping of `external` leads to where
    that is not this machine's `internal` port at `here` (lan_address, read
    now, by default) — another device's, another port of this machine, or
    this machine's at an address it has left. None where the router holds
    no mapping of it, holds this very one, or does not say in a way that can
    be compared (an error, a host name for the client): the mapper then asks
    as it did before it looked, and the check from inside is what is left."""
    try:
        mapping = u.getspecificportmapping(external, protocol)
    except Exception as e:      # miniupnpc raises bare Exception for a router's error
        logger.debug("UPnP: the router did not say who holds port %s: %s", external, e)
        return None
    if not mapping:
        return None
    here = here or lan_address(u)
    try:
        held = (ipaddress.ip_address(mapping[0]).compressed, int(mapping[1]))
        mine = (ipaddress.ip_address(here).compressed, internal)
    except (ValueError, TypeError) as e:
        logger.debug("UPnP: who holds port %s cannot be compared (the router names %r, this machine %r): %s",
                     external, mapping[0], here, e)
        return None
    return None if held == mine else held


def lease_left(u, external: int, protocol: str = "TCP") -> int:
    """The seconds the router says its mapping of `external` has left (its
    GetSpecificPortMappingEntry's lease) — 0 where it is for good, or the
    router does not say."""
    try:
        mapping = u.getspecificportmapping(external, protocol)
        return max(0, int(mapping[4])) if mapping else 0
    except Exception as e:      # a router's error, or an entry with no lease field
        logger.debug("UPnP: the router did not say how long port %s is held: %s", external, e)
        return 0


def add_mapping(u, external: int, internal: int, protocol: str = "TCP",
                lease: int = LEASE_DURATION, description: str = "",
                here: Optional[str] = None) -> bool:
    """Add one port mapping to the IGD, or renew this machine's own of that
    very port, to `here` (lan_address, read now, by default). Never asked
    over a mapping that leads elsewhere: a router that says yes to anyone
    would hand a neighbour's port over (a second node behind one router
    asked for the first one's 8801, PI-NODE-2B §8.3). Returns True on
    success; raises PermanentOnly where the router takes only a mapping for
    good and `lease` is not one."""
    here = here or lan_address(u)
    if here is None or held_elsewhere(u, external, internal, protocol, here) is not None:
        return False
    try:
        return bool(u.addportmapping(
            external, protocol, here, internal,
            description or f"Sautium ({internal})", "", lease))
    except Exception as e:      # miniupnpc raises bare Exception, its text the UPnP error's name
        if lease and str(e) == "OnlyPermanentLeasesSupported":
            raise PermanentOnly(external) from e
        logger.debug("UPnP: the router refused a mapping of %s: %s", external, e)
        return False


def answers_as_peer_surface(port: int) -> bool:
    """Whether the local port answers /health over TLS saying `sautium-peer`
    — the peer surface, and nothing else is (the Web UI says `sautium-webui`,
    over plain HTTP; the media proxy and the DLNA event port are plain HTTP
    too). The one gate before any TCP mapping, the CLI's and a node's own:
    only the peer surface may face the internet. A probe that fails is a no."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE      # telling surfaces apart, not trusting one
    try:
        with urllib.request.urlopen(f"https://127.0.0.1:{port}/health",
                                    context=ctx, timeout=3) as resp:
            health = json.loads(resp.read(65536))
    except (OSError, ValueError, http.client.HTTPException):
        return False
    return isinstance(health, dict) and health.get("type") == "sautium-peer"


def leads_here(pubkey: Callable[[], Optional[str]]) -> Callable[[str, int], Optional[bool]]:
    """The check of a mapping from inside, for the node whose key `pubkey()`
    names: dial the router's public address on the mapped port and see whose
    channel answers. True — this node's (the mapping leads here, as far as
    the router's hairpin tells); False — another node's: the port is a
    neighbour's by a forward of the router's own, which its mapping table
    does not list and its yes did not mention; None — nothing learnt (no
    hairpin, no answer, no key yet). One TLS handshake to the node's own
    public address, pinned as any peer's dial is; nothing is sent over it."""
    def check(external_ip: str, external_port: int) -> Optional[bool]:
        from desktop.p2p import peer_auth
        own = pubkey()
        if not own:
            return None
        channel = peer_auth.pinned_ssl_context(own)
        try:
            with socket.create_connection((external_ip, external_port), timeout=3) as raw:
                with channel.wrap_socket(raw):
                    return True
        except OSError:
            return False if peer_auth.seen_pubkey(channel) else None
    return check


def list_mappings(u, limit: int = 200) -> list[dict]:
    """Enumerate the router's port-mapping table."""
    out = []
    for i in range(limit):
        try:
            m = u.getgenericportmapping(i)
        except Exception:
            break
        if m is None:
            break
        out.append({
            "external": m[0], "protocol": m[1],
            "internal_host": m[2][0], "internal_port": m[2][1],
            "description": m[3],
        })
    return out


class UPnPService:
    """Manages UPnP port mappings for P2P connectivity."""

    def __init__(self, ports: list[int] = None, gate: Optional[Callable[[], bool]] = None,
                 leads_here: Optional[Callable[[str, int], Optional[bool]]] = None,
                 identity: Optional[Callable[[], Optional[str]]] = None,
                 declared: Optional[Callable[[], Optional[int]]] = None,
                 protocol: str = "TCP", description: str = ""):
        """
        Args:
            ports: list of internal TCP ports to map (sync server, Docker, etc.)
            gate: asked before every (re)map — a Docker node's check that the
                port answers as the peer surface (answers_as_peer_surface):
                behind a front another process owns it.
            leads_here: (external ip, external port) -> the module's
                leads_here() check, asked of each mapping as it is made and again
                at recheck().
            identity: the node's key, None while it has none — a Docker
                node's: a node with no identity maps no port. Its check from
                inside is pinned to no key and learns nothing, so it kept
                whatever the router gave it — a port the router's own forward
                gives a neighbour (a lab node with no account took the 8801 a
                static forward gave the master, MASTER-PI E0). recheck(), at
                the key's appearance, makes the mapping.
            declared: the external port this node states elsewhere, None
                for a node that states none — the master's, which its
                mailbox signs for every node's hint: that port alone is
                asked for, and a port that is not this node's is an error
                said, never the next port taken.
            protocol, description: what each mapping is asked as — a node's
                own are TCP; the portmap CLI keeps a UDP one too, and the
                name its owner gave it.
        """
        self._ports = ports or []
        self._protocol = protocol
        self._description = description
        self._gate = gate
        self._leads_here = leads_here
        self._identity = identity
        self._declared = declared
        self._declared_wrong: Optional[str] = None   # what was last said to be wrong with the declared port
        self._permanent_said = False                 # the router's 725, said once at warning
        self._gate_misses = 0
        self._upnp = None
        self._mapped: list[Tuple[int, int]] = []  # (external, internal)
        # The address the mappings name (lan_address at the time they were
        # made) and the router they are on (its external address and control
        # URL). After a move, `_left` keeps what the router may still hold of
        # this node's at the address it left, until each port is mapped again
        # or a lease has passed; kept across a discovery that finds no router
        # yet (a link just up)
        self._at: Optional[str] = None
        self._on: Optional[Tuple[str, str]] = None
        self._left: Optional[_Left] = None
        # One caller of the router at a time: the renewal runs in the loop's
        # executor, and the identity's event asks its recheck from a thread
        self._lock = threading.RLock()
        self._external_ip: Optional[str] = None
        # The router's external address before its last change — the
        # address the DHT's peers still see until their voters catch up
        # (chat_client.upnp_heuristic)
        self.external_ip_before: Optional[str] = None
        # The keeper's (keep_mapped) instants, on the monotonic clock: the
        # next renewal, and the one retry at the end of a lease the router
        # named for a mapping that keeps the declared port from this node.
        # Set under the lock by each round with the router, read by the
        # keeper between rounds.
        self._renew_at: Optional[float] = None
        self._retry_at: Optional[float] = None
        # The address moved (address_moved): the keeper follows it. `_check`:
        # it moved while no keeper ran yet — the keeper's first round asks
        # whether its mappings still name the address (a renewal). `_kept`:
        # a keeper runs, or its runtime said one will (will_keep) — a move
        # is then the keeper's alone to tell. `_owed`: tellings the next
        # round with a route makes whatever it finds — after no route
        # (route_lost), or for a move heard before the keeper ran; a round
        # pays only what was owed as it began (a route lost during it is
        # the next one's). All on the keeper's loop; `_wake` exists while
        # the keeper runs.
        self._follow = False
        self._check = False
        self._kept = False
        self._owed = 0
        self._wake: Optional[asyncio.Event] = None
        # Where this node stands (_position) as its runtime was last told:
        # by the runtime itself after the open or a recheck that changed a
        # mapping, by the keeper after a round that moved it. A round tells
        # a move only where it differs, so one move found by a renewal and
        # heard a moment later is told once (B-474). `_source`: the default
        # route's, read by a round with the address it maps (_here), never
        # after its calls to the router — a move during them is the next
        # round's. Under the lock
        self._source: Optional[str] = None
        self._stood: Optional[tuple] = None

    @property
    def is_available(self) -> bool:
        return HAS_UPNP

    @property
    def external_ip(self) -> Optional[str]:
        return self._external_ip

    def get_external_port(self, internal_port: int) -> Optional[int]:
        """Get the external port mapped for a given internal port."""
        for ext, intn in self._mapped:
            if intn == internal_port:
                return ext
        return None

    def open_ports(self, u=None) -> Optional[str]:
        """Map all configured ports via UPnP — the runtime's open, which it
        tells itself; on `u`, the router where the caller has just found it.

        Returns external IP if successful, None otherwise.
        """
        with self._lock:
            external_ip = self._open_ports(u)
            self._stood = self._position()
            return external_ip

    def _position(self) -> tuple:
        """Where this node stands, as its peers and its router see it: the
        address its default route leaves from (what the DHT and the master's
        probe see it come from — a VPN's, when one carries it), the address
        its mappings name, and the router they are on — each as the last
        round read it."""
        return self._source, self._at, self._on

    def _here(self, u) -> Optional[str]:
        """The address a mapping on `u` names now (lan_address), and the
        default route's source read with it."""
        self._source = default_source()
        return lan_address(u)

    def _round(self) -> None:
        """A round with the router begins: the next renewal is a renewal's
        interval from now, and a retry that is due is this round's to make
        (one still ahead stays: a renewal before it is no retry). The default
        route's source is read for a round that finds no router to ask."""
        self._source = default_source()
        now = _now()
        self._renew_at = now + LEASE_DURATION * RENEW_RATIO
        if self._retry_at is not None and self._retry_at <= now:
            self._retry_at = None

    def _open_ports(self, u=None) -> Optional[str]:
        """The full map: the router found (`u`, where the caller has just
        found it) and each port mapped to the address this node speaks to it
        from."""
        if not HAS_UPNP:
            logger.info("miniupnpc not installed — UPnP disabled")
            return None

        if not self._ports:
            return None
        self._round()
        if self._identity is not None and not self._identity():
            logger.info("UPnP: this node has no identity yet — %s is mapped once its account is made", self._ports)
            return None
        if self._gate is not None and not self._gate():
            logger.warning("UPnP: %s does not answer as the peer surface — not mapped", self._ports)
            return None

        try:
            u = u or discover_igd()
            if u is None:
                logger.info("No UPnP devices found")
                return None
            here = self._here(u)
            if here is None:
                logger.info("UPnP: no route leads to the router — nothing mapped")
                return None

            external_ip = u.externalipaddress()
            if not external_ip:
                logger.warning("UPnP: could not determine external IP")
                return None

            self._upnp = u
            self._said_external(external_ip)
            self._at = here
            self._on = (external_ip, getattr(u, "control_url", None))
            self._release_left(u, here)

            for internal_port in self._ports:
                if self.get_external_port(internal_port):
                    continue                    # held already: a recheck made it before this open
                ext = self._map_port(u, internal_port, here)
                if ext:
                    self._mapped.append((ext, internal_port))
            if len(self._mapped) == len(self._ports):
                self._forget_left()

            if self._mapped:
                mapped_str = ", ".join(
                    f"{ext}->{intn}" for ext, intn in self._mapped
                )
                logger.info(f"UPnP: {external_ip} [{mapped_str}]")
            return external_ip

        except Exception as e:
            logger.info(f"UPnP failed: {e}")
            return None

    def _declared_not_mine(self, wrong: str, message: str, *args, level: int = logging.ERROR) -> None:
        """Said at `level` when it is found and when what is wrong changes;
        a renewal that finds the same thing says it at info — the mapping is
        asked again every 7.5 minutes for as long as it lasts."""
        logger.log(logging.INFO if wrong == self._declared_wrong else level, message, *args)
        self._declared_wrong = wrong

    def _permanent_only(self, port: int) -> None:
        """The router's 725: once at warning, then quietly — it is asked
        again at each renewal, and says the same."""
        logger.log(logging.DEBUG if self._permanent_said else logging.WARNING,
                   "UPnP: the router maps a port only for good (UPnP error 725) — this node maps none so: a "
                   "permanent mapping would outlive it, and after a move would lead to whoever next holds the "
                   "address it left. %d is not mapped: this node is reachable from the internet only where a "
                   "forward of the router's own leads here", port)
        self._permanent_said = True

    def _map_declared(self, u, declared: int, internal_port: int, here: str) -> Optional[int]:
        """The one port a node that states its port elsewhere asks for. Where
        the router gives it and no other node answers there, it is this
        node's. Where it does not — held for another device, refused, or
        another node answering — no other port is taken: the node's stated
        port would name nobody, or a neighbour. That is an error said,
        unless the check from inside shows the port leads here all the same
        (a forward of the router's own to this node). Where it is held for
        this node's own address before a move, the router would not let it
        go: it is asked for again once the router says its lease ends."""
        try:
            added = add_mapping(u, declared, internal_port, self._protocol, description=self._description,
                                here=here)
        except PermanentOnly:
            self._permanent_only(declared)
            return None
        if added:
            if self._leads_here is None or self._leads_here(self._external_ip, declared) is not False:
                logger.info(f"UPnP: {self._external_ip}:{declared} -> {here}:{internal_port}")
                self._declared_wrong = None
                return declared
            try:
                u.deleteportmapping(declared, self._protocol)
            except Exception as e:      # miniupnpc raises bare Exception for a router's error
                logger.info(f"UPnP: the mapping of {declared} could not be removed: {e}")
            self._declared_not_mine(
                "answered", "UPnP: the router mapped %d, the port this node declares, but another node answers "
                "there (a forward of the router's own) — mapping removed, no other port taken: this node is "
                "not reachable at the port it declares", declared)
            return None
        held = held_elsewhere(u, declared, internal_port, self._protocol, here=here)
        left = self._current_left()
        if held is not None and left is not None and held == (left.address, internal_port):
            self._stale_own(u, declared, internal_port, left)
            return None
        leads = self._leads_here(self._external_ip, declared) if self._leads_here is not None else None
        if leads is True:
            logger.info("UPnP: %d, the port this node declares, is not mapped by it and leads here all the "
                        "same — a forward of the router's own", declared)
            self._declared_wrong = None
        elif held and self._left is not None and self._left.router == self._on \
                and held == (self._left.address, internal_port):
            # Past a lease of the move (_current_left): a router that
            # ignores the lease asked may hold this node's own mapping still,
            # and only the router ends it — or the address is another device's
            self._declared_not_mine(
                f"held {held[0]}:{held[1]}", "UPnP: %d, the port this node declares, is held on the router "
                "for %s:%d, the address this node left %d min ago — past the lease it asked, so either kept by "
                "a router that ignores the lease or another device's now; no other port taken: this node is "
                "not reachable at the port it declares", declared, held[0], held[1],
                (_now() - self._left.since) // 60)
        elif held:
            self._declared_not_mine(
                f"held {held[0]}:{held[1]}", "UPnP: %d, the port this node declares, is held on the router "
                "for %s:%d — no other port taken: this node is not reachable at the port it declares",
                declared, held[0], held[1])
        elif leads is False:
            self._declared_not_mine(
                "refused, answered", "UPnP: the router refused a mapping of %d, the port this node declares, "
                "and another node answers there — no other port taken: this node is not reachable at the "
                "port it declares", declared)
        else:
            self._declared_not_mine(
                "refused", "UPnP: the router refused a mapping of %d, the port this node declares, and the "
                "check from inside learnt nothing — no other port taken: this node is reachable at the port "
                "it declares only where a forward of the router's own leads here", declared)
        return None

    def _stale_own(self, u, declared: int, internal_port: int, mine: _Left) -> None:
        """The declared port held for this node's own address before a move,
        which the router would not let the new one remove (_release_left): it
        is free when its lease ends — the router says when — and is asked for
        again then, once (keep_mapped's one retry). A router that names no
        end, or still holds it at that retry, is asked again at each
        renewal."""
        left, gone = lease_left(u, declared, self._protocol), mine.address
        # The address left may still be this machine's (a cable put back
        # while Wi-Fi stays): the old mapping then still leads here
        leads = self._leads_here(self._external_ip, declared) if self._leads_here is not None else None
        meanwhile = ("it still leads here, through that address" if leads is True else
                     "until then this node is not reachable at the port it declares")
        level = logging.INFO if leads is True else logging.WARNING
        if left and not mine.retried:
            mine.retried = True
            self._retry_at = _now() + left + 1
            self._declared_not_mine(
                f"stale {gone} {leads}", "UPnP: %d, the port this node declares, is held on the "
                "router for %s:%d, this node's address before it moved, and the router would not let it go — "
                "its lease ends in %d s, and the port is asked for again then; %s", declared, gone,
                internal_port, left, meanwhile, level=level)
        else:
            self._declared_not_mine(
                f"stale {gone} {leads} again", "UPnP: %d, the port this node declares, is held on "
                "the router for %s:%d, this node's address before it moved; the router would not let it go "
                "%s — asked for again at each renewal; %s", declared, gone,
                internal_port, f"and holds it {left} s more" if left else "and names no end to it", meanwhile,
                level=level)

    def _map_port(self, u, internal_port: int, here: str) -> Optional[int]:
        """Map a single port, trying the same external port first. A port
        the router maps and another node answers on is given back: the
        announce would name a neighbour. A node that declares its port asks
        for that one alone (_map_declared)."""
        declared = self._declared() if self._declared is not None else None
        if declared:
            return self._map_declared(u, declared, internal_port, here)
        port = internal_port
        for _ in range(5):
            try:
                added = add_mapping(u, port, internal_port, self._protocol, description=self._description,
                                    here=here)
            except PermanentOnly:
                self._permanent_only(port)
                return None
            if added:
                if self._leads_here is None or self._leads_here(self._external_ip, port) is not False:
                    logger.info(
                        f"UPnP: {self._external_ip}:{port} -> "
                        f"{here}:{internal_port}"
                    )
                    return port
                logger.warning("UPnP: the router mapped %d, but another node answers there "
                               "(a forward of the router's own) — mapping removed", port)
                try:
                    u.deleteportmapping(port, self._protocol)
                except Exception as e:
                    logger.info(f"UPnP: the mapping of {port} could not be removed: {e}")
            port += 1
        logger.warning(f"UPnP: could not map port {internal_port}")
        return None

    def renew_ports(self) -> bool:
        """Refresh the lease on existing mappings. Routers drop a mapping
        after LEASE_DURATION; re-adding the same (ext, int) pair resets the
        timer. Without this the node silently loses internet reachability
        ten minutes after launch — outbound still works, so it looks like
        'the friend is offline'. A mapping the router will not renew — or
        that now leads elsewhere — is lost and forgotten: the node stops
        announcing its port. With none left (router rebooted, IGD gone)
        falls back to a full re-discover + re-map. A router this node now
        reaches from another address than its mappings name is an address
        that moved unheard (a system with no word of it, or a word missed):
        followed as a heard move is (follow_address). Returns True while at
        least one mapping is active."""
        if not HAS_UPNP:
            return False
        with self._lock:
            self._round()
            if self._gate is not None and self._mapped:
                # Two renewals in a row: one probe the node's own busy loop was
                # slow to answer is no reason to drop the mapping for a lease.
                self._gate_misses = 0 if self._gate() else self._gate_misses + 1
                if self._gate_misses >= 2:
                    logger.warning("UPnP: %s no longer answers as the peer surface — mapping removed",
                                   self._ports)
                    self.close_ports()
                    return False
            if self._upnp and self._mapped:
                here = self._here(self._upnp)
                if here != self._at:
                    logger.info("UPnP: this node reaches the router from %s, its mappings name %s — "
                                "following the address", here or "nowhere (no route)", self._at)
                    return self._follow_address()
                if self._renew_held(here):
                    self._read_external(self._upnp)
                    return True
                logger.info("UPnP: no mapping left after renewal — re-discovering")
                self._upnp = None
                self._external_ip = None
            self._open_ports()
            return bool(self._mapped)

    def _read_external(self, u) -> None:
        """The router's external address, asked again at a renewal: an ISP
        that hands the router another one moves no LAN address, and a
        discovery alone read it before. Left stale, it named the old one to
        the directory (public_addresses), and beside the address the DHT's
        peers now see it made the verdict's local tell say "cgnat"
        (upnp_heuristic) wherever the probe had no answer, the master
        away: announces held, relays taken. A change is where this node
        stands moving: the keeper tells it (_position). A router that does
        not say, or says no address (its WAN down), changes nothing."""
        try:
            said = u.externalipaddress()
            address = ipaddress.ip_address(said)
        except Exception as e:      # miniupnpc raises bare Exception for a router's error; ValueError
            logger.debug("UPnP: the router did not say its external address at the renewal: %s", e)
            return
        if address.is_unspecified or said == self._external_ip:
            return
        logger.info("UPnP: the router's external address is %s now (it was %s)", said, self._external_ip)
        self._said_external(said)
        self._on = (said, getattr(u, "control_url", None))

    def _said_external(self, address: str) -> None:
        """The router's external address is `address`; the one it said
        before stays named while they differ (external_ip_before) — on a
        rediscovery too, where `_external_ip` was lost meanwhile and the
        router last held (`_on`) remembers it."""
        before = self._on[0] if self._on is not None else self._external_ip
        if before is not None and before != address:
            self.external_ip_before = before
        self._external_ip = address

    def _renew_held(self, here: str) -> bool:
        """Each mapping held asked again at `here`, the address it names; one
        the router will not renew is lost. True while one is left."""
        for ext, intn in list(self._mapped):
            try:
                renewed = add_mapping(self._upnp, ext, intn, self._protocol, description=self._description,
                                      here=here)
            except PermanentOnly:
                self._permanent_only(ext)
                renewed = False
            if not renewed:
                logger.warning("UPnP: the mapping %d -> %d was not renewed — lost", ext, intn)
                self._mapped.remove((ext, intn))
        if self._mapped:
            logger.debug("UPnP: %d mappings renewed", len(self._mapped))
        return bool(self._mapped)

    def follow_address(self) -> bool:
        """The address this node leaves from moved (keep_mapped, woken by
        address_moved): the router is found again — the move may have been to
        another network — and where this node now speaks to it from another
        address than its mappings name, they follow: each mapping of this
        node's at the address it left is removed where the router lets the
        new address remove it (one that names any client does; one in secure
        mode, miniupnpd's default, does not), and each port is mapped to the
        new address as at the start — the declared port alone, never the
        next, which waits for the old mapping's lease where the router keeps
        it (_stale_own). Where nothing moved for the router the mappings are
        renewed. Returns True while at least one mapping is active."""
        if not HAS_UPNP:
            return False
        with self._lock:
            return self._follow_address()

    def _follow_address(self) -> bool:
        self._round()
        u = discover_igd()
        here = self._here(u) if u is not None else None
        try:
            external_ip = u.externalipaddress() if here is not None else None
        except Exception as e:      # miniupnpc raises bare Exception for a router's error
            logger.info("UPnP: the router found did not say its external address: %s", e)
            external_ip = None
        if not external_ip:
            # One lost reply to the search is no move: where the router held
            # still is reached from the address the mappings name, they stand
            if self._upnp is not None and self._mapped and lan_address(self._upnp) == self._at:
                logger.info("UPnP: the router did not answer the search; this node still reaches it from %s "
                            "— the mappings renewed there", self._at)
                return self._renew_held(self._at)
            logger.info("UPnP: no router answers from here now — mapped again at the next move or renewal")
            self._leave()
            self._upnp, self._external_ip = None, None
            return False
        if (external_ip, getattr(u, "control_url", None)) == self._on and here == self._at and self._mapped:
            self._upnp = u
            if self._renew_held(here):
                return True
        self._leave()
        self._open_ports(u)
        return bool(self._mapped)

    def _leave(self) -> None:
        """The mappings held name an address this node no longer speaks to
        the router from: kept in `_left` for _release_left and _stale_own,
        and no longer this node's to announce."""
        if self._mapped and self._at is not None:
            self._left = _Left(self._at, self._on, list(self._mapped))
        self._mapped.clear()
        self._at = None

    def _current_left(self) -> Optional[_Left]:
        """`_left` while it can still be this node's (_Left.current). Past
        that no retry waits for it; the address stays, to be named where the
        router still holds a port for it (_map_declared)."""
        if self._left is not None and not self._left.current:
            self._retry_at = None
            return None
        return self._left

    def _forget_left(self) -> None:
        """Nothing of this node's is left at an address it left: no retry
        waits for it."""
        self._left = None
        self._retry_at = None

    def _release_left(self, u, here: str) -> None:
        """Each mapping of this node's at the address it left, removed where
        the router lets `here` remove it — only on the router that held it,
        within a lease of the move (_Left.current), and only where that
        router still names exactly that address and port, so it is never
        another device's."""
        left = self._left
        if left is None:
            return
        gone, on, ports = left.address, left.router, left.ports
        if gone == here:
            self._forget_left()             # back at that address: its mappings are this node's again
            return
        if on != self._on:
            if left.current:
                logger.info("UPnP: the router found is not the one that held this node's mappings to %s — "
                            "they lapse there", gone)
            self._forget_left()
            return
        if self._current_left() is None:
            return                          # past a lease: what names that address is not this node's to remove
        logger.info("UPnP: this node now speaks to the router from %s (its mappings named %s)", here, gone)
        for ext, intn in ports:
            if held_elsewhere(u, ext, intn, self._protocol, here=here) != (gone, intn):
                continue
            try:
                u.deleteportmapping(ext, self._protocol)
                logger.info("UPnP: the mapping of %d to %s, the address this node left, removed", ext, gone)
            except Exception as e:      # miniupnpc raises bare Exception for a router's error
                logger.info("UPnP: the router would not let %s remove the mapping of %d to %s, the address "
                            "this node left (%s) — it ends with its lease", here, ext, gone, e)

    def recheck(self) -> bool:
        """For the moment the node's key appears or changes. A node that had
        none mapped nothing (identity): its mapping is made now. A mapping
        held is asked the check from inside again — it is pinned to the key
        — and one another node answers on is given back and the next port
        taken, as at the first map. True where a mapping changed — its
        runtime tells that itself."""
        with self._lock:
            changed = self._recheck()
            if changed:
                self._stood = self._position()
            return changed

    def _recheck(self) -> bool:
        if self._identity is not None and not self._mapped:
            self._open_ports()
            return bool(self._mapped)
        if not (self._upnp and self._mapped and self._leads_here):
            return False
        changed = False
        for ext, intn in list(self._mapped):
            if self._leads_here(self._external_ip, ext) is not False:
                continue
            logger.warning("UPnP: another node answers on the mapped port %d "
                           "(a forward of the router's own) — mapping removed", ext)
            try:
                self._upnp.deleteportmapping(ext, self._protocol)
            except Exception as e:      # miniupnpc raises bare Exception for a router's error
                logger.info(f"UPnP: the mapping of {ext} could not be removed: {e}")
            self._mapped.remove((ext, intn))
            changed = True
            if self._gate is not None and not self._gate():
                logger.warning("UPnP: %d does not answer as the peer surface — not mapped again", intn)
                continue
            here = self._here(self._upnp)
            taken = self._map_port(self._upnp, intn, here) if here else None
            if taken:
                self._mapped.append((taken, intn))
        return changed

    def will_keep(self) -> None:
        """Said by a runtime that keeps these mappings, as it opens them
        (open_ports, then keep_mapped, with no wait between): from now on a
        move is the keeper's to follow and tell — its first round's, where
        it has not started yet. Until then the runtime told such a move
        itself, and the keeper's first round told it again, the first time
        while the router still led to the address of before (B-474)."""
        self._kept = True

    def address_moved(self) -> bool:
        """The address this node leaves from moved (lan_address.AddressWatch),
        told on the keeper's loop: the keeper follows it now
        (follow_address) and tells its `on_followed` — the runtime's
        re-announce and the verdict's probe at the port named then — where
        the round moved where this node stands. A keeper its runtime said
        will come (will_keep) renews at once when it starts: the mapping
        made before it (open_ports) may name the address of before the move,
        and is followed then; told either way, as the move it is (the
        runtime's open told the mapping it made, never the move). False
        where no keeper follows (no miniupnpc, a runtime that keeps nothing,
        a keeper ended): the runtime asks those itself."""
        if not self._kept:
            return False
        if self._wake is None:
            self._check = True
            self._owed += 1
        else:
            self._follow = True
            self._wake.set()
        return True

    def route_lost(self) -> None:
        """No default route (AddressWatch's word of none), told on the
        keeper's loop: the next round that finds one tells its runtime
        whatever it finds — the watch tells the next route as a move even to
        the address of before, since what was set up then may have lapsed
        meanwhile (the DHT's keys among it). A round during the outage
        tells nothing of a move (a lost mapping, as its port): there is no
        route to re-announce from or probe at. A round under way as the
        route went pays nothing of this."""
        if self._kept:
            self._owed += 1

    def _keep_round(self, moved: bool) -> Tuple[bool, bool, bool]:
        """One round of the keeper's, in its executor: the move followed, or
        the mappings renewed (which follows a move it finds). Returns whether
        a mapping is held, whether where this node stands moved since its
        runtime was last told (_stood), and whether it has a route now."""
        with self._lock:
            held = self.follow_address() if moved else self.renew_ports()
            stood, self._stood = self._stood, self._position()
            return held, self._stood != stood, self._source is not None

    def _until_due(self) -> float:
        due = self._renew_at if self._renew_at is not None else _now() + LEASE_DURATION * RENEW_RATIO
        if self._retry_at is not None:
            due = min(due, self._retry_at)
        return max(0.0, due - _now())

    async def keep_mapped(self, internal_port: int, on_external: Callable[[Optional[int]], None],
                          on_followed: Optional[Callable[[Optional[int]], None]] = None) -> None:
        """Both runtimes' keeper of the mappings. Re-maps before the lease
        expires (at RENEW_RATIO of LEASE_DURATION): lease renewal is a
        timer-based protocol requirement, not state polling — without it the
        router silently drops the mapping and the node loses internet
        reachability (outbound still works, so it just looks like 'the
        friend is offline'). renew_ports() also recovers a rebooted router
        via full re-discover. Between renewals it waits on two things more:
        an address that moved (address_moved, an event — followed at once),
        and the one instant a router named for the end of a lease that keeps
        the declared port from this node (_stale_own). After a round that
        moved where this node stands (_position: a move heard, or found by a
        renewal, followed) the external port goes to `on_followed` whatever
        it is (the router's mapping moved, if its port did not; else
        `on_external`) — once a move: the same move heard after a renewal
        found it moves nothing more; so it does after the first round with
        a route that a telling was owed to (_owed), and never after a round
        with no route (its port alone is told); after any other round,
        an external port that changed goes to `on_external` (the DHT's
        announce port, the verdict's probe) — None when the mapping is
        gone."""
        loop = asyncio.get_running_loop()
        self._kept = True
        self._wake = asyncio.Event()
        if self._check:
            self._check = False
            self._wake.set()
        try:
            while True:
                try:
                    await asyncio.wait_for(self._wake.wait(), self._until_due())
                except asyncio.TimeoutError:
                    pass
                self._wake.clear()
                moved, self._follow = self._follow, False
                try:
                    # Read at each round: what a recheck() changed since the
                    # last one its own caller has told
                    before = self.get_external_port(internal_port)
                    owed = self._owed
                    held, followed, routed = await loop.run_in_executor(None, self._keep_round, moved)
                    if not routed:
                        followed = False         # nowhere: a lost mapping alone is said, as a port
                    elif owed:
                        followed, self._owed = True, self._owed - owed
                    if not held:
                        logger.info("UPnP: no active mapping after %s",
                                    "following the address" if followed else "renewal attempt")
                    ext_port = self.get_external_port(internal_port)
                    if followed:
                        (on_followed or on_external)(ext_port)
                    elif ext_port != before:
                        on_external(ext_port)
                except Exception:
                    logger.error("UPnP: a round of the mapping's keeper failed", exc_info=True)
        finally:
            self._wake = None
            self._kept, self._owed = False, 0

    def close_ports(self):
        """Remove all UPnP port mappings."""
        with self._lock:
            if not self._upnp:
                return
            for ext, _ in self._mapped:
                try:
                    self._upnp.deleteportmapping(ext, self._protocol)
                except Exception as e:      # miniupnpc raises bare Exception for a router's error
                    logger.info("UPnP: the mapping of %d could not be removed — it lapses with its lease: %s",
                                ext, e)
            if self._mapped:
                logger.info(f"UPnP: {len(self._mapped)} mappings removed")
            self._mapped.clear()
            self._external_ip = None
