"""
LAN peer discovery for Sautium via UDP broadcast.

Complements DHT (which works over the internet but fails for peers
behind the same NAT/router). A launcher broadcasts a small beacon on the
LAN while its owner shares (P2P sharing on); other nodes collect beacons and
expose discovered peers for sync.

Protocol (JSON over UDP broadcast, port 19002):
  {
    "sautium": 1,            # protocol version
    "beacon_id": "...",      # random per beacon: a host knows its own
    "node_id": "...",        # Ed25519 public key hex      } while P2P
    "sync_port": 19000,      # HTTP sync server port        } sharing is
    "artists": 42,           # enriched artist count (hint) } on
    "invite_code": "...",    #                              }
    "nodes": [8801]          # sibling nodes on this host (a Docker backend)
  }
With sharing off a launcher names no node of its own: it beacons only its
siblings that share (each keeps its own switch and says it in /health;
this host's address is the only way the LAN reaches them) — and nothing at
all without one.

Security: beacons are unsigned discovery hints only.  The actual
sync uses HTTPS with certificate pinning.
"""

import asyncio
import json
import logging
import secrets
import socket
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Dict, Optional, Tuple

from desktop.p2p.addrs import fmt_addr

logger = logging.getLogger(__name__)

LAN_DISCOVERY_PORT = 19002
# The sibling ports one beacon may name (a host's Docker backend and the
# like: a handful). A beacon is an unauthenticated datagram; each new address
# costs a warm-up probe.
MAX_SIBLINGS = 8
# This service's own threads — the receive on one of its own, the sends and
# the warm-up probes on the others — never the process's default executor,
# which the backend's requests and listeners share (a beacon naming dead
# addresses held them). A warm-up is a courtesy: one at a time — the other
# thread is the sends' — a new peer met meanwhile is not warmed, and the table
# holds at most MAX_PEERS addresses.
_THREADS = 2
MAX_PEERS = 256
BEACON_INTERVAL = 30          # seconds between broadcasts
PEER_EXPIRY = BEACON_INTERVAL * 4  # remove peer after 4 missed beacons
PROTOCOL_VERSION = 1
_SIBLING_HEALTH_BYTES = 256 * 1024    # of a /health answer on this host (api_client._PEER_BOUNDS)



class LANDiscovery:
    """Broadcast/listen for Sautium peers on the local network."""

    def __init__(
        self,
        sync_port: int = 19000,
        node_id: str = "",
        invite_code: str = "",
        discovery_port: int = LAN_DISCOVERY_PORT,
        localhost_probe_ports: list[int] | None = None,
        on_new_peer: Optional[Callable[[str, int], None]] = None,
    ):
        self.sync_port = sync_port
        self.node_id = node_id
        self.invite_code = invite_code
        self.discovery_port = discovery_port
        self._localhost_probe_ports = localhost_probe_ports or []
        # Fired (on the event loop) the first time an address is seen this
        # session — a beacon, a sibling node on the sender's host, or the
        # localhost Docker probe. The manager syncs on it: a node one hop
        # away is the cheapest source there is.
        self._on_new_peer = on_new_peer

        # {(ip, sync_port): {"node_id": ..., "artists": ..., "invite_code": ..., "last_seen": ...}}
        self._peers: Dict[Tuple[str, int], dict] = {}
        self._running = False
        self._pool = ThreadPoolExecutor(max_workers=_THREADS, thread_name_prefix="lan-discovery")
        self._recv = ThreadPoolExecutor(max_workers=1, thread_name_prefix="lan-receive")
        self._warming = 0
        self._sock: Optional[socket.socket] = None
        # Whether the owner shares (set_beaconing) — off until told — and
        # the wake that sends a changed beacon at once.
        self._sharing = False
        self._wake = asyncio.Event()
        # The ids of the beacons sent lately: one comes back to its own host
        # within moments, and a fresh id per beacon links none of them to
        # the next.
        self._sent_ids: deque = deque(maxlen=16)

    def set_beaconing(self, on: bool) -> None:
        """While P2P sharing is on, the beacon names this node — its key,
        username, invite code, port and library size — to every device on
        the network; while it is off, only the sibling nodes on this host
        that share (_make_beacon). The node hears others' beacons either way.
        Called on the event loop."""
        self._sharing = on
        self._wake.set()

    def beacon_now(self) -> None:
        """The beacon at once (on the event loop): this host's LAN address
        moved, and LAN peers know a node by the address its beacon comes
        from — they meet the new one now, not at the next interval. The one
        they knew ends at its expiry (PEER_EXPIRY)."""
        self._wake.set()

    @property
    def peers(self) -> list[Tuple[str, int]]:
        """Return list of (ip, sync_port) for live LAN peers."""
        self._prune()
        return list(self._peers)

    def _prune(self) -> None:
        now = time.time()
        for key in [k for k, info in self._peers.items() if now - info["last_seen"] >= PEER_EXPIRY]:
            del self._peers[key]

    def get_peer_info(self, ip: str, port: int) -> Optional[dict]:
        """Get metadata for a specific LAN peer."""
        return self._peers.get((ip, port))

    def _local_node_ports(self) -> list[int]:
        """Ports of sibling nodes found on THIS host by the localhost probe
        (a Docker backend) whose owner shares — each says so in its /health,
        and one that does not say it is not announced. They are announced so
        LAN peers can reach them at OUR address: a container cannot broadcast
        for itself, and its DHT announcement carries the router's external
        address — which nothing on the LAN can connect back to (the backend
        port is never forwarded)."""
        return sorted({port for (ip, port), info in self._peers.items()
                       if info.get("localhost") and info.get("sharing")})

    def _parse_beacon(self, data: bytes, sender_ip: str) -> Optional[Tuple[str, Optional[int], dict]]:
        """Parse beacon, return (ip, sync_port, info) or None; sync_port is
        None for a host that names only its siblings (sharing off there)."""
        try:
            msg = json.loads(data.decode("utf-8"))
        except ValueError:
            return None

        if not isinstance(msg, dict) or msg.get("sautium") != PROTOCOL_VERSION:
            return None

        # Ignore our own beacons — a siblings-only one names no node
        if msg.get("beacon_id") in self._sent_ids:
            return None
        if msg.get("node_id") and msg["node_id"] == self.node_id:
            return None

        def number(value, most: int) -> Optional[int]:
            return value if type(value) is int and 0 < value <= most else None

        def text(value) -> str:
            return value if isinstance(value, str) else ""

        # Of the kinds the walk sorts by and the dials are made of: anyone on
        # the network says these
        nodes = msg.get("nodes")
        nodes = [p for p in nodes if number(p, 65535)][:MAX_SIBLINGS] if isinstance(nodes, list) else []
        sync_port = number(msg.get("sync_port"), 65535)
        if sync_port is None and not nodes:
            return None
        return (sender_ip, sync_port, {
            "node_id": text(msg.get("node_id")),
            "artists": number(msg.get("artists"), 2 ** 31) or 0,
            "invite_code": text(msg.get("invite_code")),
            "nodes": nodes,
        })

    async def start(self):
        """Start broadcasting and listening. OSError when the machine refuses
        the UDP port (another program holds it, Windows keeps it back): the
        runtime then goes on without the LAN tier, which is a courtesy — the
        rest of P2P needs none of it."""
        if self._running:
            return
        loop = asyncio.get_event_loop()

        # Create UDP socket for both sending and receiving
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        # SO_REUSEPORT allows multiple processes on same machine (Mac Docker + Desktop)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except (AttributeError, OSError):
            pass  # Not available on all platforms
        sock.setblocking(False)
        try:
            sock.bind(("", self.discovery_port))
        except OSError:
            sock.close()
            raise
        self._sock = sock
        self._running = True
        self._pool = ThreadPoolExecutor(max_workers=_THREADS, thread_name_prefix="lan-discovery")
        self._recv = ThreadPoolExecutor(max_workers=1, thread_name_prefix="lan-receive")

        # Start listener, broadcaster, and localhost prober
        self._listen_task = asyncio.create_task(self._listen_loop(loop))
        self._broadcast_task = asyncio.create_task(self._broadcast_loop(loop))
        self._probe_task = asyncio.create_task(self._localhost_probe_loop())

        logger.info(
            f"LAN discovery started on UDP port {self.discovery_port} "
            f"(sync port {self.sync_port})"
        )

    async def stop(self):
        """Stop discovery."""
        self._running = False
        for task in (
            getattr(self, "_listen_task", None),
            getattr(self, "_broadcast_task", None),
            getattr(self, "_probe_task", None),
        ):
            if task:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        if self._sock:
            self._sock.close()
            self._sock = None
        self._pool.shutdown(wait=False, cancel_futures=True)
        self._recv.shutdown(wait=False, cancel_futures=True)

        logger.info("LAN discovery stopped")

    async def _broadcast_loop(self, loop: asyncio.AbstractEventLoop):
        """Broadcast the beacon on all network interfaces every
        BEACON_INTERVAL, and at once when the sharing switch moves; a beacon
        with nothing to say (sharing off, no sibling) is not sent."""
        while self._running:
            # Cleared before the beacon is made: a switch moved while it goes
            # out wakes the next one at once
            self._wake.clear()
            beacon = self._make_beacon(enriched_artists=0)
            if beacon is not None:
                try:
                    # Send to both global and subnet broadcast addresses.
                    # 255.255.255.255 may not cross interfaces on multi-NIC
                    # machines (Windows with VMware/VPN adapters).
                    targets = {"255.255.255.255"}
                    for bcast in self._get_broadcast_addresses():
                        targets.add(bcast)
                    for addr in targets:
                        try:
                            await loop.run_in_executor(
                                self._pool,
                                lambda a=addr: self._sock.sendto(
                                    beacon, (a, self.discovery_port)
                                ),
                            )
                        except OSError:
                            pass
                except OSError as e:
                    logger.debug(f"LAN broadcast failed: {e}")
            try:
                await asyncio.wait_for(self._wake.wait(), BEACON_INTERVAL)
            except asyncio.TimeoutError:
                pass

    @staticmethod
    def _get_broadcast_addresses() -> list[str]:
        """Get subnet broadcast addresses for all network interfaces."""
        import ipaddress
        results = []
        try:
            import psutil
            for name, addrs in psutil.net_if_addrs().items():
                for addr in addrs:
                    if addr.family == socket.AF_INET and addr.netmask:
                        try:
                            net = ipaddress.IPv4Network(
                                f"{addr.address}/{addr.netmask}", strict=False
                            )
                            bcast = str(net.broadcast_address)
                            if bcast != addr.address:
                                results.append(bcast)
                        except ValueError:
                            pass
        except ImportError:
            # psutil not available — fallback to common subnets
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.connect(("8.8.8.8", 80))
                ip = s.getsockname()[0]
                s.close()
                # Assume /24
                parts = ip.split(".")
                parts[3] = "255"
                results.append(".".join(parts))
            except Exception:
                pass
        return results

    async def _listen_loop(self, loop: asyncio.AbstractEventLoop):
        """Listen for beacons from other peers."""
        while self._running:
            try:
                data, addr = await loop.run_in_executor(
                    self._recv, lambda: self._receive_with_timeout()
                )
                if data is None:
                    continue

                sender_ip = addr[0]
                parsed = self._parse_beacon(data, sender_ip)
                if parsed and len(self._peers) >= MAX_PEERS:
                    self._prune()
                if (parsed and parsed[1] is not None and len(self._peers) >= MAX_PEERS
                        and (parsed[0], parsed[1]) not in self._peers):
                    parsed = None              # a full table takes no new address
                if parsed:
                    ip, port, info = parsed
                    key = (ip, port)
                    is_new = port is not None and key not in self._peers
                    info["last_seen"] = time.time()
                    if port is not None:
                        self._peers[key] = info
                    if is_new:
                        logger.info(
                            f"LAN peer discovered: {ip}:{port} "
                            f"({info['artists']} artists)"
                        )
                        # Warm up TLS connection in background so first
                        # sync doesn't hit cold-start latency
                        asyncio.ensure_future(
                            self._warmup_peer(loop, ip, port)
                        )
                        if self._on_new_peer:
                            self._on_new_peer(ip, port)
                    # Sibling nodes on the sender's host (its Docker backend):
                    # reachable at the sender's address, invisible otherwise.
                    for extra in info.get("nodes", ()):
                        sib = (ip, extra)
                        if sib == (ip, port) or (sib not in self._peers
                                                 and len(self._peers) >= MAX_PEERS):
                            continue
                        sib_new = sib not in self._peers
                        self._peers[sib] = {
                            "node_id": "", "artists": 0,
                            "invite_code": "",
                            "last_seen": info["last_seen"],
                            "sibling_of": info["node_id"],
                        }
                        if sib_new:
                            logger.info(
                                f"LAN peer discovered: {ip}:{extra} "
                                f"(node on peer host)"
                            )
                            asyncio.ensure_future(
                                self._warmup_peer(loop, ip, extra)
                            )
                            if self._on_new_peer:
                                self._on_new_peer(ip, extra)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.debug(f"LAN listen error: {e}")
                await asyncio.sleep(1)

    def _receive_with_timeout(self, timeout: float = 2.0):
        """Blocking receive with timeout (run in executor)."""
        import select
        if self._sock is None:
            return None, None
        ready, _, _ = select.select([self._sock], [], [], timeout)
        if ready:
            try:
                return self._sock.recvfrom(1024)
            except OSError:
                return None, None
        return None, None

    async def _warmup_peer(
        self, loop: asyncio.AbstractEventLoop, ip: str, port: int
    ):
        """Do a background health check to warm up TLS/ARP/routing state —
        none while another is (a courtesy, never a queue)."""
        if self._warming >= _THREADS - 1:
            return
        import ssl
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE

        def _probe():
            # Watched like every peer exchange: the node's stop ends it
            # (api_client.end_peer_exchanges) — a pool thread the
            # interpreter's exit joins, held by a peer that answers nothing
            from desktop.api_client import _Exchange, _peer_opener
            exchange = _Exchange(5)
            try:
                _peer_opener(ctx, exchange).open(
                    f"https://{fmt_addr(ip, port)}/health", timeout=5,
                ).close()
            except Exception:
                pass
            finally:
                exchange.close()

        self._warming += 1
        try:
            await loop.run_in_executor(self._pool, _probe)
            logger.debug(f"LAN peer warmup done: {ip}:{port}")
        except Exception:
            pass
        finally:
            self._warming -= 1

    async def _localhost_probe_loop(self):
        """Probe docker_ports on localhost for Docker backends.

        Docker containers can't do UDP broadcast, so we actively probe
        known ports on localhost. Checks /health for a sautium-peer signature.
        In this service's pool: Windows takes two seconds to refuse a closed
        loopback port, and on the loop each of them stopped the whole peer
        surface, chat and wake streams with it.
        """
        import urllib.request
        import ssl

        def _ask(url: str, **kw) -> dict:
            with urllib.request.urlopen(url, timeout=2, **kw) as answer:
                return json.loads(answer.read(_SIBLING_HEALTH_BYTES).decode())

        loop = asyncio.get_running_loop()
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE

        while self._running:
            for port in self._localhost_probe_ports:
                if port == self.sync_port:
                    continue
                for scheme in ("https", "http"):
                    try:
                        url = f"{scheme}://127.0.0.1:{port}/health"
                        kw = {"context": ctx} if scheme == "https" else {}
                        data = await loop.run_in_executor(self._pool, lambda: _ask(url, **kw))
                        if data.get("type") == "sautium-peer":
                            key = ("127.0.0.1", port)
                            is_new = key not in self._peers
                            self._peers[key] = {
                                "node_id": "",
                                "artists": 0,
                                "last_seen": time.time(),
                                "localhost": True,
                                "scheme": scheme,
                                "sharing": data.get("sharing") is True,
                            }
                            if is_new:
                                logger.info(
                                    f"Localhost peer discovered: "
                                    f"{scheme}://127.0.0.1:{port}"
                                )
                                if self._on_new_peer:
                                    self._on_new_peer("127.0.0.1", port)
                            break
                    except Exception:
                        continue
                else:
                    # No node's answer: what the sibling said before no longer
                    # holds, and a beacon names it only on its word
                    known = self._peers.get(("127.0.0.1", port))
                    if known is not None:
                        known["sharing"] = False
            await asyncio.sleep(BEACON_INTERVAL)

    def update_enriched_count(self, count: int):
        """Update the artist count sent in beacons."""
        # The broadcast loop reads this on next iteration
        self._enriched_count = count

    def find_peer_by_invite_code(self, invite_code: str) -> Optional[Tuple[str, int]]:
        """Find a LAN peer by invite code. Returns (ip, port) or None."""
        now = time.time()
        for (ip, port), info in self._peers.items():
            if now - info["last_seen"] >= PEER_EXPIRY:
                continue
            if info.get("invite_code") == invite_code:
                return (ip, port)
        return None

    def find_peer_by_node_id(self, node_id: str) -> Optional[Tuple[str, int]]:
        """Find a LAN peer by public key hex. Returns (ip, port) or None."""
        if not node_id:
            return None
        now = time.time()
        for (ip, port), info in self._peers.items():
            if now - info["last_seen"] >= PEER_EXPIRY:
                continue
            if info.get("node_id") == node_id:
                return (ip, port)
        return None

    def _make_beacon(self, enriched_artists: int = 0) -> Optional[bytes]:
        """The beacon as it stands, or None when there is nothing to say.
        While P2P sharing is on it names this node and the siblings on its
        host that share; while it is off, only those siblings — a container
        cannot broadcast for itself, and it keeps its own switch — and with
        none, nothing. `nodes` and `beacon_id` are optional — older peers
        ignore them, so they need no protocol bump."""
        local_nodes = self._local_node_ports()
        if not self._sharing and not local_nodes:
            return None
        beacon_id = secrets.token_hex(8)
        self._sent_ids.append(beacon_id)
        payload = {"sautium": PROTOCOL_VERSION, "beacon_id": beacon_id}
        if self._sharing:
            payload.update(
                node_id=self.node_id,
                sync_port=self.sync_port,
                artists=getattr(self, "_enriched_count", enriched_artists),
                invite_code=self.invite_code,
            )
        if local_nodes:
            payload["nodes"] = local_nodes
        return json.dumps(payload, separators=(",", ":")).encode("utf-8")
