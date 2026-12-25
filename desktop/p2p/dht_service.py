"""
libtorrent DHT service for Sautium.

Two announce layers, by design (2026-07-11):

  1. NODE — one key, SHA1("Sautium-node"), announced by every node. This is
     the discovery highway: a peer finds nodes with ONE lookup and then asks
     each for an inventory, which answers "what do you have of mine?" for a
     whole library in a single HTTP call. Announcing every artist instead
     never paid for itself — the sync flow only ever used those per-artist
     announcements as a generator of *some* productive peer, and a library
     of N artists cost N announcements to answer a question one answers.
  2. TAIL — targeted SHA1("Sautium-artist:" + uuid) keys for a bounded set
     of the node's RAREST owned artists. Announcing a popular artist is
     wasted traffic (every second node has them, inventory finds them
     anyway); a rare one is invisible to a random peer sample, so it earns
     an exact key. Budget ~300 keys instead of thousands.

Bucketing artists into a fixed number of slots was considered and rejected:
slot occupancy is driven by the ANNOUNCER's library size, so with thousands
of artists every slot is occupied on every node — a slot lookup returns
~the whole network, i.e. exactly what the node key returns, for a thousand
times the announce cost.

The node key deliberately has no shard suffix yet. When the network outgrows
one key (hot-key eviction on the 8 nodes storing it), nodes start ALSO
announcing SHA1("Sautium-node" + prefix) levels; the global key stays, so
old and new clients keep seeing each other.

The TAIL — announced and searched — is gated on the SIZE of the network
(desktop/p2p/network_size.py): a per-artist key can only ever name a node
the node key already carries, so it earns its traversal only once the node
key is too big to enumerate. Until then `set_tail_enabled(False)` holds it,
and the tail is registration only.

Announces and lookups of the tail draw on ONE budget, the traversal lane
(_TraversalLane): a get_peers traversal is what either costs the network
(an announce adds one write at its end), so one initiation at a time at the
measured-safe spacing, whoever asks, split fairly between the two.

One class for both runtimes: the launcher's P2PManager and the Docker
backend (backend/main.py) each run it — the backend's trimmed copy, which
had no lookup_user and no reachability gate, was retired 2026-11-17 (B-91).
"""

import asyncio
import contextlib
import hashlib
import logging
import random
import socket
import threading
import time
from collections import deque
from typing import Callable, Optional

from desktop.p2p import load_meter

logger = logging.getLogger(__name__)

try:
    import libtorrent as lt
    HAS_LIBTORRENT = True
except ImportError:
    HAS_LIBTORRENT = False
    # Only a fact here — whether it matters is the caller's: a launcher-mode
    # backend (P2P_SYNC_PORT=0) has no libtorrent by design, the launcher's
    # own process runs the DHT; the launcher says "LAN only" at its start.
    logger.debug("libtorrent not importable in this interpreter")


# Prefix for artist infohash computation
INFOHASH_PREFIX = "Sautium-artist:"
INFOHASH_PREFIX_USER = "Sautium-user:"
INFOHASH_PREFIX_CAP = "Sautium-cap:"
INFOHASH_PREFIX_NODE = "Sautium-node"
INFOHASH_PREFIX_RELAYED = "Sautium-relayed:"

# DHT re-announce interval (seconds). Also the length of one tail pass:
# entries live 15-30 min, so refreshing every key once per interval is
# exactly enough and nothing is gained by going faster.
REANNOUNCE_INTERVAL = 15 * 60  # 15 minutes

# Announce-storm history (e0d409b): each announce fans out into a get_peers
# traversal, so a tight loop floods the host NAT with UDP and starves
# concurrent flows — on the Docker master it measurably knocked out the
# HQPlayer control socket every 15 minutes. That was answered with a brake
# (hold while the node is busy), which had the announcer alternate between
# storming and standing still, and standing still is what dropped the node
# out of the DHT. The rate is now safe BY CONSTRUCTION: the tail drips one
# key at a time, spaced so a full pass takes exactly one entry lifetime, and
# only ONE traversal is ever in flight.
#
# The floor is the MEASURED-safe rate, not a token minimum: probing the
# HQPlayer control socket from inside the Docker container while announcing
# (2026-08-24) gave 60/60 connects at 0.33/s, 20/36 at 5/s (p90 2.1 s) and
# 0/22 at 25/s. So the announcer never goes faster than one key per 3 s,
# whatever the tail size — a spacing floor of 0.5 s would have let a tail
# over ~450 keys drift into the untested range between those points.
#
# The cost is that a tail bigger than REANNOUNCE_INTERVAL/3 keys cannot
# refresh inside one entry lifetime, and that is the right trade: its
# oldest keys expire and come back on the next pass, so presence degrades
# smoothly with tail size instead of the announcer taking the audio path
# down with it.
#
# The spacing is the floor of the traversal LANE, which the tail shares
# with the rare-artist lookups of the sync walk: both sides waiting means
# strict alternation, so each gets half of REANNOUNCE_INTERVAL/3 = 300
# initiations per lifetime. The shipped sync.announce_limit of 150 is that
# half — a pass is exactly one lifetime with the search running beside it.
# Since 2026-12-01 the node's own keys take the lane too (its third side:
# RELAY-ADMIT-1-PROPOSAL §13), so every announce the node makes keeps to the
# floor: a node's handful of keys costs the tail nothing worth saying; a full
# relay's ~206 take every other turn for ~21 min of a cycle, when the tail
# and the search have a quarter each and a tail pass runs longer than its 15
# minutes — its oldest keys lapse and come back, as with an oversized tail.
MIN_ANNOUNCE_SPACING = 3.0
TAIL_IDLE_RECHECK = 60.0

# How long to wait for DHT bootstrap (seconds)
DHT_BOOTSTRAP_TIMEOUT = 30
# A routing table of fewer nodes is no usable one: it answers few lookups, and
# it is never saved over the last that was
USABLE_NODES = 20
# How many nodes of the last usable table are asked for the way in, beside the
# routers: a random few, for a table holds hundreds and some answer
JOIN_NODES = 64
# While the table fills: how often it is read (libtorrent has no event for its
# size), how long the routers' names are waited for before the nodes known
# already are asked alone, and how long those asked have to answer before a
# word asks again (seconds)
TABLE_LOOK = 1.0
ROUTER_NAMES_S = 1.0
ANSWER_S = 3.0
# How long the service's stop waits for its save of the routing table: inside
# the ten seconds a backend's stop has in all (the launcher's; the compose
# files give fifteen), whatever the database's connection does
STOP_SAVE_S = 5.0

# How long to wait for get_peers results, and the collection window a
# want_all lookup spends gathering replies. 15 s because a traversal runs
# ~19 s but every reply arrives in its first seconds (measured 2026-08-24:
# three holders at 0.4, 0.4 and 1.4 s), so the tail of the traversal only
# costs latency — on an empty key it is pure dead time, which is what the
# sync walk's rare-artist step used to burn.
GET_PEERS_TIMEOUT = 15

# Peer cache TTL (seconds)
PEER_CACHE_TTL = 30 * 60  # 30 minutes

# The capabilities the DHT has a key for (Sautium-cap:<name>): what this node
# offers strangers (node_hints.capabilities, which the directory's listing
# reads too) as far as the DHT carries it. Sync, slices and the rest are found
# through the discovery key and /health.
CAPABILITY_KEYS = ("mbdump", "lbdump", "relay")

# Bootstrap DHT routers (the last is libtorrent's own default)
DHT_ROUTERS = [
    ("router.bittorrent.com", 6881),
    ("dht.transmissionbt.com", 6881),
    ("router.utorrent.com", 6881),
    ("dht.libtorrent.org", 25401),
]


def artist_infohash(artist_uuid: str) -> bytes:
    """Compute SHA1 infohash for an artist UUID."""
    return hashlib.sha1(
        f"{INFOHASH_PREFIX}{artist_uuid}".encode()
    ).digest()


def user_infohash(invite_code: str) -> bytes:
    """Compute SHA1 infohash for a user invite code (for DHT announce/lookup)."""
    return hashlib.sha1(
        f"{INFOHASH_PREFIX_USER}{invite_code}".encode()
    ).digest()


def relayed_infohash(pubkey_hex: str) -> bytes:
    """The key every relay of a client announces beside the client's invite
    (RELAY-ADMIT-1 Q11): derived from the client's KEY, so the relays that
    carry it find each other whatever name the client's invites bear — the
    count of desktop/p2p/relay_admit.py reads this key's replies."""
    return hashlib.sha1(f"{INFOHASH_PREFIX_RELAYED}{pubkey_hex.lower()}".encode()).digest()


def capability_infohash(capability: str) -> bytes:
    """Compute SHA1 infohash for a node capability (e.g. 'mbdump' — the node
    serves MB dump slices). One well-known infohash per capability lets
    dump-less nodes discover volunteer dump holders beyond known peers."""
    return hashlib.sha1(
        f"{INFOHASH_PREFIX_CAP}{capability}".encode()
    ).digest()


def node_infohash(prefix: str = "") -> bytes:
    """Compute SHA1 infohash of the node-discovery key. `prefix` is the
    (currently unused) shard level — empty means the global key every node
    announces; see the module docstring for the growth path."""
    return hashlib.sha1(
        f"{INFOHASH_PREFIX_NODE}{prefix}".encode()
    ).digest()


def _drawn_from(node_id: bytes, address: str) -> bool:
    """Whether a DHT node id was drawn from this IPv4 address (BEP 42): its
    first 21 bits are the CRC-32C of the address, masked, with the low three
    bits of the id's last byte on top."""
    masked = bytearray(a & m for a, m in zip(socket.inet_aton(address), (0x03, 0x0F, 0x3F, 0xFF)))
    masked[0] |= (node_id[19] & 7) << 5
    crc = 0xFFFFFFFF
    for byte in masked:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0x82F63B78 if crc & 1 else 0)
    return (crc ^ 0xFFFFFFFF) >> 11 == int.from_bytes(node_id[:3], "big") >> 3


def _said_if_failed(task: asyncio.Task) -> None:
    if not task.cancelled() and task.exception() is not None:
        logger.error("DHT: filling the routing table failed", exc_info=task.exception())


class _TraversalLane:
    """One traversal initiation at a time, at the measured-safe spacing,
    shared by the node's own keys, the tail announcer and the rare-artist
    search.

    The keys (the node, its user, its capabilities — "own" — then the
    invites and keys it announces for relay clients — "keys") have half the
    lane whenever anything else waits, all of it otherwise, the node's own
    before its clients'; they are never held while HQPlayer plays and never
    slowed by the load pace — the pace spaces the tail's and the search's
    turns from each other, not the keys' — how peers find the node goes on.
    Every grant keeps the same floor from the last, so every announce the
    node makes, its keys' included, keeps to the measured-safe rate by
    construction (RELAY-ADMIT-1-PROPOSAL §13). The tail and the search share
    the rest.

    An announce and a lookup cost the network the same thing — the
    get_peers traversal (an announce adds one write at its end) — so they
    draw on one budget: MIN_ANNOUNCE_SPACING × pace between any two
    initiations, whoever asks. Both sides waiting → strict alternation,
    half the lane each; one side idle → the other has it all. A caller
    awaits its turn and initiates; the lane sleeps the spacing before the
    next grant, so the floor holds by construction rather than by every
    caller remembering it. The 20-wide lookup burst the sync walk used to
    fire (50 keys, three waves of 15 s) is exactly what this rules out.
    """

    SIDES = ("own", "keys", "tail", "search")
    KEYS = ("own", "keys")

    def __init__(self, spacing: float, pace):
        self._spacing = spacing
        self._pace = pace                    # () -> multiplier, read per grant
        self._waiting = {side: deque() for side in self.SIDES}
        self._last = "search"                # the tail goes first on a tie
        self._keys_last = False              # the last grant was the keys'
        self._next_any = 0.0                 # loop time: the floor from the last grant
        self._next_other = 0.0               # loop time: the paced floor from the tail's or search's
        self._kick = asyncio.Event()
        self._task: Optional[asyncio.Task] = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        for queue in self._waiting.values():
            while queue:
                fut = queue.popleft()
                if not fut.done():
                    fut.cancel()

    async def slot(self, side: str) -> float:
        """Return when this caller may initiate ONE traversal: the loop time
        of its grant, the instant the next grant's floor counts from — when
        the caller resumes (late, on a loaded machine) is not the lane's."""
        fut = asyncio.get_event_loop().create_future()
        self._waiting[side].append(fut)
        self._kick.set()
        return await fut

    def _ready(self, side: str) -> bool:
        queue = self._waiting[side]
        while queue and queue[0].done():          # a waiter that gave up
            queue.popleft()
        return bool(queue)

    def _next(self, others_barred: bool) -> Optional[tuple[str, asyncio.Future]]:
        """The side granted next: the keys every other grant while another
        side waits, the node's own first; the tail and the search in turn —
        neither while barred (the music, or their paced floor not reached)."""
        others = [] if others_barred else [side for side in ("tail", "search") if self._ready(side)]
        keys = next((side for side in self.KEYS if self._ready(side)), None)
        if keys and not (others and self._keys_last):
            side = keys
        elif others:
            side = others[0]
            if len(others) == 2:
                side = "search" if self._last == "tail" else "tail"
            self._last = side
        else:
            return None
        self._keys_last = side in self.KEYS
        return side, self._waiting[side].popleft()

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        listening = load_meter.listening
        while True:
            self._kick.clear()
            now = loop.time()
            if now < self._next_any:
                await asyncio.sleep(self._next_any - now)
                continue
            # The tail's announces and the rare lookups are the node's own
            # traversals: none is begun while HQPlayer plays on this machine
            # (LISTEN-YIELD-1) — a closed switch holds nothing. The keys go
            # on: how peers find the node.
            held = listening.active and not listening.closed
            due = now >= self._next_other
            granted = self._next(held or not due)
            if granted is None:
                others = self._ready("tail") or self._ready("search")
                if others and held:
                    # the music's stop, or a key to announce meanwhile
                    await listening.hold_async(until=self._kick)
                elif others:
                    # their paced floor, or a key to announce meanwhile
                    try:
                        await asyncio.wait_for(self._kick.wait(), self._next_other - now)
                    except asyncio.TimeoutError:
                        pass
                else:
                    await self._kick.wait()
                continue
            side, fut = granted
            now = loop.time()
            self._next_any = now + self._spacing
            if side not in self.KEYS:
                self._next_other = now + self._spacing * self._pace()
            fut.set_result(now)


class DHTService:
    """libtorrent-based DHT service for per-artist peer discovery."""

    def __init__(self, *, sharing_enabled: Callable[[], bool], listen_port: int = 19001,
                 http_port: int = 19000, state_store=None):
        """
        Args:
            sharing_enabled: whether this node passes on what it holds
                ("P2P sharing", and its second switch sync.pass_on) — off, the rare-artist
                tail is held: it would advertise analysis the node refuses
                to serve, and name the artists it holds analysis for.
            listen_port: UDP port for libtorrent DHT operations
            http_port: TCP port of the HTTP sync server (announced to peers)
            state_store: desktop/p2p/dht_state.DhtStateStore — the routing
                table snapshot loaded at start and saved every re-announce
                cycle and on stop. None = cold bootstrap every run.
        """
        self._sharing_enabled = sharing_enabled
        self.listen_port = listen_port
        self.http_port = http_port
        self._announce_port = http_port  # may differ if UPnP maps to another port
        # Reachability gate (set_verdict): an unreachable node's announces
        # carry a dead address — they pollute lookups for everyone and burn
        # traffic. Lookups and LAN discovery are unaffected by it.
        self._verdict: tuple[str, Optional[int]] = ("unknown", None)
        self._announces_enabled = True
        # The keys' cycle's wake (reannounce_now). Made here, so a wake asked
        # before the cycle runs (the gate opened while the start's announces
        # were held) is its first turn; an Event binds to a loop at its
        # first wait, the cycle's
        self._keys_now = asyncio.Event()
        # Network-size gate (desktop/p2p/network_size.py): the tail is
        # announced and searched only once the node key is too big to
        # enumerate. Off until the owner of this service has measured.
        self._tail_enabled = False
        self._pace = lambda: 1.0     # load_meter.announce_pace when installed
        self._lane = _TraversalLane(MIN_ANNOUNCE_SPACING, lambda: self._pace())
        # Where the DHT's peers see this node (_peers_see): for each address
        # it listens on, each a way out of its own, the node id drawn there
        # and the address it was drawn from — None: one nobody named
        self._seen: dict[bytes, tuple[bytes, Optional[str]]] = {}
        self._seen_elsewhere_cb: Optional[Callable[[], None]] = None
        self._session: Optional[object] = None  # lt.session
        self._announced: set[str] = set()  # artist UUIDs currently announced
        self._user_invite_code: Optional[str] = None  # user's invite code
        self._capabilities: set[str] = set()  # announced node capabilities
        # Invite codes announced ON BEHALF of relay clients (Phase D). BT DHT
        # does not verify infohash ownership — that is the feature: a CGNAT
        # node cannot announce itself, so its relay does, and a sender's
        # ordinary lookup_user() finds the relay's address. Withdrawn the
        # moment the client's wake subscription closes; the voucher (held by
        # the sync server) is what makes the claim provable to senders.
        self._client_invites: set[str] = set()
        # Their keys, announced beside the invites (relayed_infohash), the
        # key's infohash (hex) -> the key, and who hears the replies an
        # announce of one brings back: libtorrent answers an announce, as a
        # lookup, with the announcers each node it asks stores (measured
        # 2026-12-01, RELAY-ADMIT-1-PROPOSAL §11.1) — the relay's count of
        # the other relays carrying its client (desktop/p2p/relay_admit.py).
        self._client_keys: set[str] = set()
        self._client_hashes: dict[str, str] = {}
        self._client_announcers_cb: Optional[Callable[[str, list], None]] = None
        self._peer_cache: dict[str, list[tuple[str, int, float]]] = {}
        self._running = False
        self._alert_task: Optional[asyncio.Task] = None
        # Pending lookups: infohash_hex -> list of futures
        # ih_hex -> [(future, want_all)]. want_all waits out the collection
        # window instead of returning on the first fragment; see _lookup.
        self._pending_lookups: dict[str, list[tuple[asyncio.Future, bool]]] = {}
        # ih_hex -> peers seen so far in the traversal currently in flight.
        self._lookup_buffers: dict[str, set[tuple[str, int]]] = {}
        self._state_store = state_store
        # The last usable table as saved: its nodes are asked for the way in
        self._last_table: Optional[bytes] = None
        # The routers' addresses, as their names gave them and as the session
        # has them; `_named` is set once the asking under way is over
        self._found: set[tuple[str, int]] = set()
        self._routers: set[tuple[str, int]] = set()
        self._named: Optional[asyncio.Event] = None
        # Set once the routing table is usable (or the bootstrap window
        # ended) — announces and lookups wait on it, nothing else does.
        self._ready: Optional[asyncio.Event] = None
        # Whether the routing table filled from nodes that answered — the
        # internet reached — at the start or later
        self.bootstrapped = False
        # The start's window ended with no table: the runtime went on without
        self._let_go = False
        self._joined_cb: Optional[Callable[[], None]] = None
        # A key was announced over an empty table: nobody heard it
        self._unheard = False
        # A word that the network is there, not yet acted on (network_answers)
        self._word = False
        self._fill_task: Optional[asyncio.Task] = None
        self._window: Optional[asyncio.TimerHandle] = None

    @property
    def is_available(self) -> bool:
        return HAS_LIBTORRENT

    @property
    def announced_count(self) -> int:
        return len(self._announced)

    def set_announce_port(self, port: int):
        """Update the port used in DHT announcements (e.g., from UPnP) — the
        gate asks the verdict again at it."""
        if port != self._announce_port:
            logger.info(
                f"DHT announce port changed: {self._announce_port} -> {port}"
            )
            self._announce_port = port
            self._gate()

    def set_pace_provider(self, fn) -> None:
        """Multiplier for the announce chunk pause (desktop/p2p/load_meter.py:
        1× when the node is idle, up to 8× under load or playback) — the
        playback-aware throttling of the announce sweep."""
        self._pace = fn

    def set_verdict(self, status: str, port: Optional[int]):
        """The reachability verdict (chat_client) and the port it was made at
        gate ALL this node's announces: they go out while it is unknown — a
        node not yet checked names its best guess — or reachable at the port
        announced, and are held while it is cgnat or unreachable, or
        reachable only at another port: a mapping lost or moved since, until
        a verdict at this one (B-441). The announce port's every move asks
        the gate again (set_announce_port), so no announce names a port the
        verdict was not made at — whose passive proof is a Host header its
        sender writes (chat_client.note_inbound_reachable)."""
        self._verdict = (status, port)
        self._gate()

    def _gate(self) -> None:
        status, port = self._verdict
        enabled = status == "unknown" or (status == "reachable" and port == self._announce_port)
        if enabled != self._announces_enabled:
            logger.info("DHT announces %s (reachability verdict: %s%s, announced port %d)",
                        "enabled" if enabled else "suppressed", status,
                        f" at port {port}" if port is not None else "", self._announce_port)
            self._announces_enabled = enabled
            if enabled:
                # Held until now: the DHT has had none of them, or old ones
                self.reannounce_now()

    def reannounce_now(self) -> None:
        """The keys' cycle at once, not at its next turn (on the loop): the
        node's LAN address moved, or its announces were let out again — what
        the DHT holds of this node is told again now, or as the cycle starts.
        Gated as every cycle is."""
        self._keys_now.set()

    def set_tail_enabled(self, enabled: bool):
        """Gate the per-artist tail — announced and searched — by the
        network-size verdict (see __init__). The node key is unaffected."""
        if enabled != self._tail_enabled:
            logger.info(
                "DHT rare-artist tail %s (network-size verdict)",
                "enabled" if enabled else "held",
            )
            self._tail_enabled = enabled

    @property
    def tail_enabled(self) -> bool:
        return self._tail_enabled

    async def start(self):
        """Create the libtorrent session and start bootstrapping. Returns at
        once: the routing table warms up in the background and `_ready` is
        set when it has enough nodes (or the bootstrap window ended) — see
        _fill. Announces and lookups await wait_ready(); the rest of
        the node must not, a cold bootstrap is up to 30 s."""
        if not HAS_LIBTORRENT:
            logger.warning("libtorrent not available, DHT service disabled")
            return

        settings = {
            "listen_interfaces": f"0.0.0.0:{self.listen_port}",
            # Begun by _ask_the_way, with the routers' addresses in hand
            "enable_dht": False,
            "dht_bootstrap_nodes": "",
            "enable_lsd": False,
            "enable_upnp": False,   # Phase P3
            "enable_natpmp": False,  # Phase P3
            # Cap aggregate DHT UDP egress — a get_peers traversal fans out
            # exponentially and bursts above the paced initiation rate.
            "dht_upload_rate_limit": 16000,
            # status_notification for external_ip_alert alone (_peers_see): in
            # a session with no torrent it brings two listen_succeeded_alert
            # per address opened beside it, and nothing by the hour (measured
            # 2026-12-25)
            "alert_mask": int(
                lt.alert.category_t.dht_notification
                | lt.alert.category_t.dht_operation_notification
                | lt.alert.category_t.status_notification
            ),
        }
        params = lt.session_params(settings)
        saved = None
        if self._state_store:
            saved = await asyncio.get_event_loop().run_in_executor(
                None, self._state_store.load)
        if saved:
            try:
                params.dht_state = lt.read_session_params(saved).dht_state
                self._last_table = saved
                logger.info(f"DHT: routing table restored ({len(saved)} bytes)")
            except Exception as e:
                logger.warning(f"DHT: saved state unreadable, bootstrapping cold: {e}")
        self._session = lt.session(params)

        self._running = True
        self._ready = asyncio.Event()
        self._window = asyncio.get_running_loop().call_later(DHT_BOOTSTRAP_TIMEOUT, self._window_over)
        self._lane.start()
        self._alert_task = asyncio.create_task(self._poll_alerts())
        logger.info(f"DHT bootstrapping on UDP port {self.listen_port}...")
        self._begin_fill()

    def _window_over(self) -> None:
        """The start goes on without a usable table: a thin one still answers
        some lookups, and waiters must not hang on a dead network."""
        logger.warning(f"DHT bootstrap: {self._nodes()} nodes (wanted {USABLE_NODES}, "
                       f"timeout {DHT_BOOTSTRAP_TIMEOUT}s)")
        self._window = None
        self._let_go = True
        self._ready.set()

    def network_answers(self) -> None:
        """A word that the network is there (on the loop): this machine's
        address is held anew, the master's stream connected, a verdict says
        reachable. A usable table takes nothing from it. An empty one is
        filled now, and what was announced over it is told again: nothing in
        libtorrent does that for a session begun with no network, nor for an
        address it opens later (_ask_the_way)."""
        if not self._running:
            return
        # libtorrent hears an address move by itself, in its own time: asked
        # here, the table read next is the one at the addresses held now
        self._session.reopen_network_sockets(0)       # 0: no port mapped
        if self._nodes() < USABLE_NODES or self._unheard or not self.bootstrapped:
            self._begin_fill()

    def set_joined_listener(self, cb: Callable[[], None]) -> None:
        """`cb()`, once, when the routing table is usable for the first time
        after the start's window ended without: what the runtime did at the
        start without the network gets its due. On the loop."""
        self._joined_cb = cb

    def _nodes(self) -> int:
        return self._session.status().dht_nodes if self._session else 0

    def _begin_fill(self) -> None:
        self._word = True
        if self._fill_task is None or self._fill_task.done():
            self._fill_task = asyncio.create_task(self._fill())
            self._fill_task.add_done_callback(_said_if_failed)

    async def _fill(self) -> None:
        """Fill the routing table, one try at a time: a word that comes
        during one is its own (_join), or asks for the next."""
        while self._word:
            if self._nodes() < USABLE_NODES and not await self._join():
                continue
            self._word = False
            late = self._let_go and not self.bootstrapped
            self.bootstrapped = True
            if self._window is not None:
                self._window.cancel()
                self._window = None
            self._ready.set()
            logger.info("DHT bootstrap complete (%d nodes)", self._nodes())
            if self._unheard:
                self._unheard = False
                self.reannounce_now()
            if late and self._joined_cb is not None:
                self._joined_cb()
            # Snapshot right away: a process that never reaches a clean stop
            # (docker kill, a crash, a power cut) must still leave the next
            # start a warm table, not depend on the shutdown path.
            asyncio.get_running_loop().run_in_executor(None, self._save_state)

    async def _join(self) -> bool:
        """Whether the routing table came to be usable: True when it has the
        nodes, False when none came for the bootstrap window, counted from
        the last name, node or word. A node counts once it answered: a
        restored table's nodes are only where its pings start.

        While nobody answers, a word asks the way anew, and so does a
        router's name that was answered after the last ask. Once somebody
        did, the table fills by itself and is left to it: asking anew would
        throw it away."""
        loop = asyncio.get_running_loop()
        self._word = anew = False
        stale = not self._ask_names()        # an asking older than the word: once more when it is over
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._named.wait(), ROUTER_NAMES_S)
        asked, most, came = None, 0, loop.time()
        while self._running and loop.time() < came + DHT_BOOTSTRAP_TIMEOUT:
            nodes = self._nodes()
            if nodes >= USABLE_NODES:
                return True
            if nodes > most or not self._named.is_set():
                most, came = max(most, nodes), loop.time()
            if self._word and not nodes:
                self._word, anew, came = False, True, loop.time()
                stale = not self._ask_names()
            if stale and self._named.is_set():
                stale = False
                if not nodes:
                    self._ask_names()
            if asked is None or (not nodes and loop.time() >= asked + ANSWER_S
                                 and (anew or self._found - self._routers)):
                if self._ask_the_way():
                    asked = came = loop.time()
                    anew = False
            await asyncio.sleep(TABLE_LOOK)
        return False

    def _ask_the_way(self) -> bool:
        """Ask for the way into the network, whoever is known: the public
        routers, at the addresses their names have now, and nodes of the last
        usable table. False when nobody is.

        libtorrent's own way in is asked once. It looks the routers' names up
        as a session starts and keeps a failure for 150 s, asks a restored
        table's nodes once, and gives neither to the DHT node of an address
        opened later: a session begun with no network, or one whose address
        went and came back, stood with an empty table for good (measured on
        2.1.3, 2026-12-24; 2.0.11 reads the same). So the names are asked
        here, and the DHT is switched off and on around them, which begins it
        once with all of them; the session, its port and its alerts stay.
        That empties the table, so one with somebody in it is given the nodes
        alone."""
        begun = self._session.is_dht_running()
        nodes = self._last_nodes()
        new = self._found - self._routers
        if not (self._routers or new or nodes):
            return False
        nodes = random.sample(nodes, min(len(nodes), JOIN_NODES))
        if self._nodes():
            for node in nodes:
                self._session.add_dht_node(node)
            return bool(nodes)
        self._session.apply_settings({"enable_dht": False})
        for address in new:
            self._session.add_dht_router(*address)
        self._routers |= new
        if begun:                                # else they are in the state it begins from
            for node in nodes:
                self._session.add_dht_node(node)
        self._session.apply_settings({"enable_dht": True})
        return True

    def _ask_names(self) -> bool:
        """Look the routers' names up — False while that is under way: their
        addresses land in `_found` as they come. One name after another, so on
        a machine whose names are not there yet each is asked later than the
        last, for as long as its resolver waits (10 s, commonly). On a thread
        of its own, which nothing waits for: the loop's executor is the whole
        process's, and its threads are waited for at the exit."""
        if self._named is not None and not self._named.is_set():
            return False
        loop, named = asyncio.get_running_loop(), asyncio.Event()
        self._named = named

        def tell(what: Callable, *args) -> None:
            with contextlib.suppress(RuntimeError):      # the loop closed meanwhile: nobody asks any more
                loop.call_soon_threadsafe(what, *args)

        def ask() -> None:
            try:
                for host, port in DHT_ROUTERS:
                    if not self._running:
                        return
                    try:
                        answers = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_DGRAM)
                    except OSError as e:
                        logger.debug("DHT: the router %s has no address now: %s", host, e)
                    else:
                        tell(self._found.update, {address[:2] for *_, address in answers})
            finally:
                tell(named.set)

        threading.Thread(target=ask, name="dht-router-names", daemon=True).start()
        return True

    def _last_nodes(self) -> list[tuple[str, int]]:
        """The IPv4 nodes of the last usable table (the session listens on IPv4)."""
        if self._last_table is None:
            return []
        state = lt.bdecode(self._last_table).get(b"dht state") or {}
        return [(socket.inet_ntoa(node[:4]), int.from_bytes(node[4:6], "big"))
                for node in state.get(b"nodes", [])]

    async def wait_ready(self, timeout: Optional[float] = None) -> bool:
        """Block until the routing table is usable, or the bootstrap window
        ended (see _fill)."""
        if not self._ready:
            return False
        try:
            await asyncio.wait_for(self._ready.wait(), timeout)
            return True
        except asyncio.TimeoutError:
            return False

    def _save_state(self) -> None:
        """Snapshot the routing table (dht_state only) into the store — a
        usable one: a table the network left empty would take the way back in
        from the next start. Executor-safe: session_state() is a synchronous
        round-trip into libtorrent's thread."""
        if not (self._session and self._state_store):
            return
        try:
            if self._nodes() < USABLE_NODES:
                logger.debug("DHT: %d nodes — the last usable table stays saved", self._nodes())
                return
            buf = self._dht_state()
            self._last_table = bytes(buf)
            self._state_store.save(buf)
        except Exception as e:
            logger.warning(f"DHT: state save failed: {e}")

    def _dht_state(self) -> bytes:
        """The session's DHT, bencoded: its ids and its nodes."""
        flags = lt.save_state_flags_t.save_dht_state
        if hasattr(self._session, "session_state"):
            return lt.write_session_params_buf(self._session.session_state(flags))
        # libtorrent 2.0.x bindings: the deprecated save_state() entry
        # carries the same "dht state" dict, and read_session_params reads it
        # back (verified 2026-09-06).
        return lt.bencode(self._session.save_state(flags))

    @property
    def seen_addresses(self) -> frozenset[str]:
        """The internet addresses the DHT's peers see this node at: one,
        commonly; two on a machine with two ways out (a VPN beside its
        router); none before the first of them spoke. The word of strangers:
        chat_client.public_addresses says where it counts."""
        return frozenset(address for _id, address in self._seen.values() if address)

    def _peers_see(self, named: Optional[str]) -> None:
        """An external_ip_alert: the peers' vote on where they see this node
        has another outcome, at one of the addresses it listens on. The alert
        does not say at which, and `named` is the LAST voter's word, not the
        outcome (libtorrent 2.0.11 and 2.1.3): a voter that says nonsense,
        where its vote is the one that turns it, names its nonsense. The
        session does know the outcome: it draws its node id at each address
        from it (BEP 42). So the word is taken where an id was drawn from it,
        and what was held is let go where the id no longer is: a wrong word
        leaves the address unknown until the next change. (An id holds 20 of
        an address's 32 bits: a wrong word passes once in a million.)

        None: no alert, the keys' cycle. A way out that is gone (a tunnel
        put down) posts nothing, and its address goes here; so is a change
        whose alert a full queue dropped heard here, without its name."""
        state = lt.bdecode(self._dht_state()).get(b"dht state") or {}
        before, self._seen = self._seen, {}
        moved = False
        for entry in state.get(b"node-id", ()):
            node_id, at = entry[:20], entry[20:]
            id_before, held = before.get(at, (None, None))
            seen = next((address for address in (named, held)
                         if address and _drawn_from(node_id, address)), None)
            if at in before:
                if seen == held and (seen or node_id == id_before):
                    self._seen[at] = before[at]
                    continue
                moved = True
                logger.info("DHT: peers see this node at %s now (it was %s)",
                            seen or "another address, not named", held or "not named")
            elif not seen:
                continue
            self._seen[at] = (node_id, seen)
        if moved and self._seen_elsewhere_cb is not None:
            self._seen_elsewhere_cb()

    async def stop(self):
        """Shut down libtorrent session."""
        self._running = False
        if self._window is not None:
            self._window.cancel()
            self._window = None
        await self._lane.stop()
        tasks = [task for task in (self._alert_task, self._fill_task) if task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)     # a fill that failed was said as it did
        saved = True
        if self._session:
            # Off the loop, as every other save, and waited for only so long:
            # a save that does not return — a periodic one caught on a peer
            # that vanished holds the store, and this one waits behind it —
            # must not hold the node's stop with it. Nor its exit: a thread of
            # the loop's executor is one asyncio.run's close waits for, so the
            # save is a daemon thread's own (B-155)
            loop = asyncio.get_running_loop()
            done = asyncio.Event()

            def save() -> None:
                try:
                    self._save_state()
                finally:
                    # a loop closed meanwhile: the stop gave this save up already
                    with contextlib.suppress(RuntimeError):
                        loop.call_soon_threadsafe(done.set)

            threading.Thread(target=save, name="dht-stop-save", daemon=True).start()
            try:
                await asyncio.wait_for(done.wait(), STOP_SAVE_S)
            except TimeoutError:
                saved = False
            if not saved:
                logger.warning(f"DHT: state not saved at the stop: the database did not answer in {STOP_SAVE_S:g} s")
            self._session.pause()
            del self._session
            self._session = None
        if self._state_store and saved:
            # Saved through the connection the store has held since the
            # start's load (a PostgreSQL told to stop takes no new one), and
            # only now let go: PostgreSQL waits for its clients to leave
            self._state_store.close()
        self._announced.clear()
        self._peer_cache.clear()
        logger.info("DHT service stopped")

    async def _announce(self, infohash: bytes, side: str = "own",
                        still: Callable[[], bool] = lambda: True) -> None:
        """One announce of one of the node's keys on the lane — its own
        ("own") before its clients' ("keys"); never a burst: a restart's
        clients, a cycle's start. `still()` is asked at the turn: a client
        let go while it waited is not announced."""
        await self._lane.slot(side)
        if self._session and self._announces_enabled and still():
            if not self._nodes():
                self._unheard = True         # told again once the table fills (_fill)
            self._session.dht_announce(lt.sha1_hash(infohash), self._announce_port, 0)

    async def announce_user(self, invite_code: str):
        """Announce user's invite code in DHT for friend discovery."""
        if not self._session:
            return
        self._user_invite_code = invite_code
        if not self._announces_enabled:
            return
        await self._announce(user_infohash(invite_code))
        logger.info(f"DHT: user announced ({invite_code})")

    async def lookup_user(self, invite_code: str) -> list[tuple[str, int]]:
        """Find a user by their invite code. Returns list of (ip, port)."""
        return await self._lookup(user_infohash(invite_code),
                                  f"user:{invite_code}")

    def set_client_announcers_listener(self, cb: Callable[[str, list], None]) -> None:
        """`cb(client pubkey, [(ip, port), ...])` for each reply to this
        node's announce of a relay client's key — at its first announce and
        at every re-announce. On the loop the alerts are read on."""
        self._client_announcers_cb = cb

    def set_seen_elsewhere_listener(self, cb: Callable[[], None]) -> None:
        """`cb()` when the DHT's peers come to see this node at another
        internet address than they did — never at the first sighting: what
        they reach there is the verdict's first check's to find. The word is
        strangers', who can make it as often as they forge it: it asks the
        probe and nothing more (ChatClient.probe_again). On the loop the
        alerts are read on."""
        self._seen_elsewhere_cb = cb

    async def announce_client(self, invite_code: str, pubkey: str):
        """Announce a relay CLIENT from this node (Phase D): its invite, which
        senders look up, and its key, which the client's other relays count
        by. Idempotent; joins the periodic re-announce cycle until withdrawn."""
        if invite_code in self._client_invites and pubkey in self._client_keys:
            return
        self._client_invites.add(invite_code)
        self._client_keys.add(pubkey)
        self._client_hashes[relayed_infohash(pubkey).hex()] = pubkey
        if not self._session or not self._announces_enabled:
            return
        await self._announce(user_infohash(invite_code), "keys",
                             lambda: invite_code in self._client_invites)
        await self._announce(relayed_infohash(pubkey), "keys",
                             lambda: pubkey in self._client_keys)
        logger.info(f"DHT: client announced on behalf ({invite_code})")

    def withdraw_client(self, invite_code: str, pubkey: str):
        """Stop re-announcing a client. The already-published DHT entries
        age out on their own — the decay window every dead announce has, and
        senders survive it by trying the next candidate."""
        self._client_invites.discard(invite_code)
        self._client_keys.discard(pubkey)
        self._client_hashes.pop(relayed_infohash(pubkey).hex(), None)

    async def announce_node(self):
        """Announce this node on the discovery key — the highway a peer
        finds us by (one lookup, then inventory). Cheap: one announce
        regardless of library size."""
        if not self._session or not self._announces_enabled:
            return
        await self._announce(node_infohash())
        logger.info(f"DHT: node announced (port {self._announce_port})")

    async def lookup_nodes(self) -> list[tuple[str, int]]:
        """Find Sautium nodes on the discovery key. Returns (ip, port).

        want_all: this is the sync walk's only organic source of peers, and
        one holder's fragment of the busiest key in the network is not a
        sample worth acting on."""
        return await self._lookup(node_infohash(), "node", want_all=True)

    async def announce_capability(self, capability: str):
        """Announce a node capability (e.g. 'mbdump') on its well-known infohash."""
        if not self._session:
            return
        self._capabilities.add(capability)
        if not self._announces_enabled:
            return
        await self._announce(capability_infohash(capability))
        logger.info(f"DHT: capability announced ({capability})")

    def withdraw_capability(self, capability: str):
        """Drop a capability from the re-announce cycle (e.g. a full relay
        stops advertising). Nothing removes what was published: BEP 5 has no
        withdrawal and libtorrent offers none, so the entry lapses at the
        storing nodes' own expiry — 45 min after its last announce on
        libtorrent's storage, another implementation's on its own."""
        self._capabilities.discard(capability)

    async def hold_capability(self, capability: str, held: bool):
        """A capability as the node's state says now: announced when it
        becomes held — the re-announce cycle keeps it from then on —
        withdrawn when not."""
        if not held:
            self.withdraw_capability(capability)
        elif capability not in self._capabilities:
            await self.announce_capability(capability)

    async def hold_offer(self, offer) -> None:
        """The capability keys as what this node offers strangers says now
        (node_hints.capabilities, the directory's listing's source too, with
        relay already narrowed by the caller to a node that may relay and has
        room): each of CAPABILITY_KEYS held while in `offer`, withdrawn when
        not."""
        for capability in CAPABILITY_KEYS:
            await self.hold_capability(capability, capability in offer)

    async def lookup_capability(self, capability: str,
                                want_all: bool = False) -> list[tuple[str, int]]:
        """Find nodes announcing a capability. Returns list of (ip, port).
        `want_all` for a caller off the critical path that needs every
        holder (the slice sources), not the first reply's view."""
        return await self._lookup(capability_infohash(capability),
                                  f"cap:{capability}", want_all=want_all)

    async def announce_artists(self, artist_uuids: list[str]):
        """Register the rare-artist tail (see module docstring). The caller
        decides WHICH artists — this is a bounded set, not the library.

        Registration only: the drip loop does the announcing. A caller
        handing us 300 keys must not become 300 traversals right now, which
        is exactly what the old startup sweep did on every boot."""
        new_uuids = set(artist_uuids) - self._announced
        if not new_uuids:
            return

        self._announced.update(new_uuids)
        logger.info(
            f"DHT tail: +{len(new_uuids)} rare artists "
            f"({len(self._announced)} total)"
        )

    async def _lookup(self, infohash: bytes, cache_key: str,
                      want_all: bool = False,
                      metered: bool = False) -> list[tuple[str, int]]:
        """get_peers on an infohash, with the shared peer cache.

        `metered`: take a turn on the traversal lane first — the tail
        lookups of the sync walk are bulk and go through the budget; the
        node, user and capability keys are single, latency-bound and do not.

        One traversal answers with one alert PER responding node, so the
        first reply carries one holder's view, not the set (measured
        2026-08-24 on Sautium-cap:mbdump: three replies, three different
        holders, 0.4-1.4 s apart). `want_all` therefore waits out the
        collection window and returns the union — node discovery needs it,
        because a partial answer there means a peer that exists is simply
        never contacted, and that path has no second tier to catch it.

        The default stays first-reply: the chat paths run this on the
        critical path of every message and must not wait, and they do have
        further tiers. They still profit from a lookup of the same key in
        flight: what it gathered so far is their answer.
        """
        cached = self._get_cached_peers(cache_key)
        if cached is not None:
            return cached

        if not self._session:
            return []

        # A traversal over a table still bootstrapping finds nothing and
        # burns its whole window; wait the bootstrap out first (bounded).
        await self.wait_ready(DHT_BOOTSTRAP_TIMEOUT)
        if metered:
            await self._lane.slot("search")
            if not self._session:
                return []

        sha1 = lt.sha1_hash(infohash)
        ih_hex = sha1.to_string().hex()

        loop = asyncio.get_event_loop()
        future = loop.create_future()
        waiter = (future, want_all)
        self._pending_lookups.setdefault(ih_hex, []).append(waiter)

        self._session.dht_get_peers(sha1)

        try:
            peers = await asyncio.wait_for(future, timeout=GET_PEERS_TIMEOUT)
        except asyncio.TimeoutError:
            # want_all always lands here — nothing resolves it early, the
            # timeout IS its collection window.
            peers = sorted(self._lookup_buffers.get(ih_hex, ()))
        finally:
            waiters = self._pending_lookups.get(ih_hex)
            if waiters and waiter in waiters:
                waiters.remove(waiter)
            if waiters is not None and not waiters:
                del self._pending_lookups[ih_hex]
            if ih_hex not in self._pending_lookups:
                self._lookup_buffers.pop(ih_hex, None)

        if not peers:
            logger.debug(f"DHT lookup found nothing for {cache_key}")
            return []

        now = time.time()
        self._peer_cache[cache_key] = [(ip, port, now) for ip, port in peers]
        return peers

    async def lookup_artist(self, artist_uuid: str) -> list[tuple[str, int]]:
        """Find peers announcing this specific artist — the targeted path for
        residual rare artists a node-discovery sweep failed to cover. Metered:
        one lane turn per key."""
        return await self._lookup(artist_infohash(artist_uuid), artist_uuid,
                                  metered=True)

    async def lookup_artists_batch(
        self, artist_uuids: list[str]
    ) -> dict[str, list[tuple[str, int]]]:
        """{artist_uuid: [(ip, port), ...]} for the ones somebody announces.

        Every key waits for its lane turn, so initiations are spaced by the
        lane (3 s alone, 6 s with the tail beside it) while the replies are
        awaited concurrently — a slice of 50 takes minutes, never a burst.
        """
        results = {}

        async def _one(uuid):
            peers = await self.lookup_artist(uuid)
            if peers:
                results[uuid] = peers

        await asyncio.gather(*(_one(uuid) for uuid in artist_uuids),
                             return_exceptions=True)
        return results

    def _get_cached_peers(
        self, artist_uuid: str
    ) -> Optional[list[tuple[str, int]]]:
        """Get cached peers if not expired."""
        entries = self._peer_cache.get(artist_uuid)
        if entries is None:
            return None
        now = time.time()
        valid = [(ip, port) for ip, port, ts in entries
                 if now - ts < PEER_CACHE_TTL]
        if not valid:
            del self._peer_cache[artist_uuid]
            return None
        return valid

    async def periodic_reannounce(self):
        """Keep this node's DHT presence alive — two INDEPENDENT cycles.

        They shared one loop until 2026-08-24, and the tail starved the
        keys: on the master a 300-key pass ran 36-59 minutes while the node
        key — three announces, nothing to pace — waited behind it. A DHT
        entry lives 15-30 min, so the node dropped out of discovery between
        passes and the sync walk could not find it at all.
        """
        await asyncio.gather(self._reannounce_keys(), self._reannounce_tail())

    def _keys(self) -> list[tuple[bytes, str, Callable[[], bool]]]:
        """Every key this node keeps announced — (infohash, lane side, still
        held?) — the discovery key first, the node's own before its clients'."""
        keys = [(node_infohash(), "own", lambda: True)]
        code = self._user_invite_code
        if code:
            keys.append((user_infohash(code), "own", lambda: self._user_invite_code == code))
        keys += [(capability_infohash(cap), "own", lambda c=cap: c in self._capabilities)
                 for cap in sorted(self._capabilities)]
        # Relay clients (announce-on-behalf, Phase D) — their invites and
        # keys, bounded by the relay cap; one let go mid-cycle is skipped.
        keys += [(user_infohash(c), "keys", lambda c=c: c in self._client_invites)
                 for c in sorted(self._client_invites)]
        keys += [(relayed_infohash(k), "keys", lambda k=k: k in self._client_keys)
                 for k in sorted(self._client_keys)]
        return keys

    async def _reannounce_keys(self):
        """Node, user, relay clients and capabilities, every
        REANNOUNCE_INTERVAL — one key at a time on the lane's keys side, so a
        cycle is a drip, never a burst at its start. A full relay holds
        2 + 2×RELAY_CAP_MAX + its capabilities keys (~206): alone on the lane
        a cycle takes 206 × 3 s ≈ 10 min of its 15; with the tail or the
        search waiting the keys have every other grant and a cycle stretches
        to ~21 min — inside an entry's life (45 min) — while the node's
        announces stay at one per 3 s in all (RELAY-ADMIT-1-PROPOSAL §13)."""
        took = 0.0
        # The start announced every key already (announce_node and the rest):
        # the first cycle is one interval on, or at the first reannounce_now
        while self._running:
            try:
                await asyncio.wait_for(self._keys_now.wait(), max(0.0, REANNOUNCE_INTERVAL - took))
            except asyncio.TimeoutError:
                pass
            # A table being filled is told the keys once it is
            if self._fill_task is not None and not self._fill_task.done():
                await asyncio.wait({self._fill_task}, timeout=DHT_BOOTSTRAP_TIMEOUT)
            self._keys_now.clear()
            self._unheard = False
            started = time.monotonic()
            if self._running and self._session and self._announces_enabled:
                keys = self._keys()
                for key, side, still in keys:
                    if not self._running or not self._session:
                        return
                    await self._announce(key, side, still)
                logger.info(
                    f"DHT keys re-announced: node + user + "
                    f"{len(self._client_invites)} clients + "
                    f"{len(self._capabilities)} capabilities "
                    f"({len(keys)} keys in {time.monotonic() - started:.0f} s)"
                )
                # The table moved since the last snapshot; keep the stored one
                # fresh so the next start rejoins from nodes that are alive.
                await asyncio.get_event_loop().run_in_executor(
                    None, self._save_state)
            if self._session:
                self._peers_see(None)
            # The word of a node no other reaches (a bridged container with no
            # account, the master away): a table the network left without
            # nodes heard none of the keys, and one libtorrent filled by
            # itself is said by nobody
            self.network_answers()
            took = time.monotonic() - started

    async def _reannounce_tail(self):
        """The rare-artist tail as a continuous drip — no sweep, no sleep
        between passes: the spacing IS the cadence. One key every
        REANNOUNCE_INTERVAL/len(tail) seconds means a pass lasts exactly one
        entry lifetime, so every key is refreshed just as it would expire.
        Each key takes its turn on the traversal lane, which is what holds
        the instantaneous rate to one initiation whatever else is running.

        The tail is re-read each pass, so a set that grew or shrank between
        passes re-spaces itself without any bookkeeping. Held entirely while
        the network-size verdict says the node key still lists everyone,
        while P2P sharing is off, and while the routing table is empty."""
        while self._running:
            uuids = sorted(self._announced)
            if (not uuids or not self._session or not self._announces_enabled
                    or not self._tail_enabled or not self._sharing_enabled() or not self._nodes()):
                await asyncio.sleep(TAIL_IDLE_RECHECK)
                continue

            spacing = max(MIN_ANNOUNCE_SPACING, REANNOUNCE_INTERVAL / len(uuids))
            logger.info(
                f"DHT tail pass: {len(uuids)} rare artists, "
                f"{spacing:.1f}s apart"
            )
            for uuid in uuids:
                if not self._running or not self._session:
                    return
                if (not self._announces_enabled or not self._tail_enabled
                        or not self._sharing_enabled() or not self._nodes()):
                    break
                await self._lane.slot("tail")
                if not self._running or not self._session:
                    return
                self._session.dht_announce(
                    lt.sha1_hash(artist_infohash(uuid)), self._announce_port, 0)
                await asyncio.sleep(spacing * self._pace())

    async def _poll_alerts(self):
        """Poll libtorrent alerts and dispatch to handlers."""
        while self._running:
            try:
                if self._session:
                    alerts = self._session.pop_alerts()
                    for alert in alerts:
                        self._handle_alert(alert)
            except Exception as e:
                logger.debug(f"Alert polling error: {e}")
            await asyncio.sleep(0.5)

    def _handle_alert(self, alert):
        """Handle a libtorrent alert."""
        if isinstance(alert, lt.external_ip_alert):
            self._peers_see(str(alert.external_address))
            return
        if isinstance(alert, lt.dht_get_peers_reply_alert):
            ih_hex = alert.info_hash.to_string().hex()
            raw_peers = alert.peers()
            # libtorrent >= 2.1 returns list[tuple[str,int]],
            # older versions return list[tcp_endpoint]
            peers = []
            for p in raw_peers:
                if isinstance(p, tuple):
                    peers.append((str(p[0]), int(p[1])))
                else:
                    peers.append((p.address().to_string(), p.port()))
            logger.debug(
                f"DHT get_peers reply: {ih_hex[:16]}... "
                f"→ {len(peers)} peers"
            )
            client = self._client_hashes.get(ih_hex)
            if client is not None and self._client_announcers_cb is not None:
                try:
                    self._client_announcers_cb(client, peers)
                except Exception as e:
                    logger.warning("DHT: the client announcers' listener failed: %s", e)

            # Buffered only for a lookup in flight: an announce's replies
            # (every key this node announces) would otherwise stay here for
            # good.
            waiters = self._pending_lookups.get(ih_hex)
            if not waiters:
                return
            buffered = self._lookup_buffers.setdefault(ih_hex, set())
            buffered.update(peers)
            snapshot = sorted(buffered)
            still_waiting = [(fut, want_all) for fut, want_all in waiters
                             if want_all]
            for fut, want_all in waiters:
                if not want_all and not fut.done():
                    fut.set_result(snapshot)
            if still_waiting:
                self._pending_lookups[ih_hex] = still_waiting
            else:
                del self._pending_lookups[ih_hex]

    def get_dht_stats(self) -> dict:
        """Return DHT statistics for UI display."""
        if not self._session:
            return {
                "available": HAS_LIBTORRENT,
                "running": False,
                "nodes": 0,
                "announced_artists": 0,
                "user_announced": False,
                "cached_peers": 0,
            }
        status = self._session.status()
        return {
            "available": True,
            "running": self._running,
            "nodes": status.dht_nodes,
            "announced_artists": len(self._announced),
            "tail_enabled": self._tail_enabled,
            "user_announced": self._user_invite_code is not None,
            "cached_peers": sum(
                len(v) for v in self._peer_cache.values()
            ),
        }
