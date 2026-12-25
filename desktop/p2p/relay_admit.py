"""A relay's slot is for a node that needs one, and one key holds a bounded
number of relays (RELAY-ADMIT-1, BACKLOG B-164) — the checks both relay
surfaces run on a voucher's slot (backend/routers/peer_chat.py,
desktop/p2p/sync_server.py), one implementation: the two must agree exactly.

A voucher's slot opens as before; two checks run BESIDE it and either keep it
or end it (the stream's last frame, `relay_refused`, then the key's next dial
meets a 409 with the same body for REFUSAL_TTL):

- **The knock.** The client says the port it announces (`port=` on the wake
  stream); the relay dials the stream's own source there, pinned to the
  client's key — the reachability probe's call-back, which both probe routes
  call from here too. A client that answers as its own peer surface needs no
  relay. It corrects an honest node with a stale verdict; a modified one can
  always not answer.
- **The count.** Every relay of a client announces the client's KEY beside
  its invite (`Sautium-relayed:{pubkey}`, dht_service.relayed_infohash — the
  name in an invite is the client's to choose, the key is not), and the
  relay's own announce of it hands back the other announcers (libtorrent's
  reply alerts, measured 2026-12-01 — RELAY-ADMIT-1-PROPOSAL §11.1, §13
  Q11). Only a relay that PROVES the client's
  voucher counts — the senders' own test (`voucher_holder`): an announce
  proves nothing, a dead relay's entry outlives it, and a third party can
  announce anyone's invite from any number of ports but cannot sign the
  victim's voucher, so a flood can only hide relays (fails open). A relay
  given a voucher keeps proving it until it lapses, carrying the client or
  not; the honest client's voucher book (chat_client._vouch, since
  2026-12-20, B-460) lets at most MAX_OTHERS peer relays hold a live one
  beside the master, so relays a stranger announces and the client dialled
  cannot make this count refuse it either — but for a client older than the
  book, and an account on two machines, each with a book of its own. Past
  MAX_OTHERS others the slot ends. Counted again whenever a new
  announcer appears for the key (the 15-minute re-announce's replies), so a
  client that dialled many relays at once is caught at the next cycle.

Only a voucher's slot is checked: a friend's bare stream — every node's
stream to the master — never is. A pass is remembered PASS_TTL, a refusal
REFUSAL_TTL, in the process: a restart forgets both.
"""

import asyncio
import ipaddress
import logging
import math
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Callable, Iterable, NamedTuple, Optional
from urllib.parse import quote

from desktop.p2p import addrs, peer_auth, wire
from desktop.p2p.chat_wire import VOUCHER_TTL, voucher_payload

logger = logging.getLogger(__name__)

# Peer relays a node holds on top of the master (chat_client.ChatClient's K).
PEER_RELAY_K = 2
# Other relays proven to carry a key past which a slot ends: the master and
# K peer relays are the honest set, so the newest of them sees K others; one
# place more is a second machine of the same account (one key, its own K) or
# a relay whose stream to the client died unnoticed. Four relays a key. The
# honest client's voucher book holds as many peer relays (chat_client._vouch).
MAX_OTHERS = PEER_RELAY_K + 1
PASS_TTL = VOUCHER_TTL
REFUSAL_TTL = 3600
# Endpoints one count verifies, one per address first, and checks (a knock
# or a count) running at once on this relay across every key.
VERIFY_MAX = 8
CHECKS_AT_ONCE = 8
# Keys whose verdict is remembered; endpoints a live slot keeps that did not
# prove the voucher (a pass keeps only those that did — VERIFY_MAX at most);
# and the least time between two counts that no new endpoint asked for.
TABLE_MAX = 10_000
UNPROVEN_MAX = 32
RECOUNT_MIN = 300
# The call-back's whole exchange, and what the dialled /health may answer.
KNOCK_TIMEOUT = 3.0
# The least time between two probes answered to one key: the master's route
# keeps it (429 within it), and the node that asks waits it out itself
# (ChatClient._rest).
PROBE_COOLDOWN = 60
KNOCK_HEALTH_CAP = 256 * wire.KiB
# A relay candidate's /health and voucher: a few hundred bytes each.
VERIFY_TIMEOUT = 5
VERIFY_CAP = 64 * wire.KiB

OWN_ADDRESS = "the address is this node's own"


_PUBKEY = re.compile(r"[0-9a-f]{64}")


def canonical_pubkey(pubkey: str) -> bool:
    """A key as nodes write it — 64 lowercase hex — the one spelling the
    relay's tables may be keyed by."""
    return isinstance(pubkey, str) and _PUBKEY.fullmatch(pubkey) is not None


def valid_port(raw) -> Optional[int]:
    """A port as the probe route takes one — an integer in 1..65535 — or
    None: no port, no knock, never an error that ends the slot."""
    try:
        port = int(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return port if 0 < port < 65536 else None


# ---------------------------------------------------------------------------
# The knock: the probe's call-back
# ---------------------------------------------------------------------------

class Knock(NamedTuple):
    reachable: Optional[bool]      # None: no verdict from this vantage
    same_router: bool = False
    error: Optional[str] = None


def no_vantage(source_ip: str, own_addresses: Callable[[], frozenset]) -> Optional[Knock]:
    """The vantage rule, before any dial: a source that is not globally
    routable is a call-back into the LAN (or this host's own loopback), and
    one at this node's own public address stands behind this node's router —
    a call-back there lands on the router's forward of the port, whoever
    serves it. Neither is a verdict."""
    if not addrs.is_internet_vantage(source_ip):
        return Knock(None, False, "source not globally routable")
    if addrs.canon_host(source_ip) in own_addresses():
        return Knock(None, True, OWN_ADDRESS)
    return None


async def call_back(source_ip: str, port: int, client_pubkey: str, own_pubkey: str) -> Knock:
    """Dial the client's /health at the address its request came from, on
    the port it names — never an address a caller supplies, so the relay
    reflects nothing at a third party.

    The pin to the client's key is checked INSIDE the TLS handshake
    (peer_auth._PinnedSSLObject.do_handshake, which asyncio's SSL transport
    runs before it hands the connection to aiohttp): a source address shared
    by many — a carrier's NAT, an office — can make this dial complete a
    handshake with someone else's port, never send them a request byte."""
    import aiohttp
    host = addrs.fmt_addr(source_ip, port)
    channel = peer_auth.pinned_ssl_context(client_pubkey)
    reachable, error = False, None
    try:
        async with aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(ssl=channel),
            timeout=aiohttp.ClientTimeout(total=KNOCK_TIMEOUT),
        ) as session:
            async with session.get(f"https://{host}/health", allow_redirects=False) as r:
                data = await wire.read_json(r, KNOCK_HEALTH_CAP)
                reachable = r.status == 200 and data.get("node_id") == client_pubkey
                if not reachable:
                    error = "identity mismatch"
    except Exception as e:
        error = type(e).__name__
    if not reachable and peer_auth.seen_pubkey(channel) == own_pubkey.lower():
        # The call-back met this node itself: the client stands behind our
        # router, and nothing was learned about it.
        return Knock(None, True, OWN_ADDRESS)
    return Knock(reachable, False, None if reachable else error)


def probe_answer(result: Knock, source_ip: str, port: int) -> dict:
    """What `/api/relay/probe-connect` says of a call-back, made or not —
    both probe routes."""
    payload = {"reachable": result.reachable, "observed_ip": source_ip, "tested_port": port}
    if result.same_router:
        payload["same_router"] = True
    if result.error:
        payload["error"] = result.error
    return payload


async def knock(source_ip: str, port: int, client_pubkey: str, own_pubkey: str,
                own_addresses: Callable[[], frozenset]) -> Knock:
    return (no_vantage(source_ip, own_addresses)
            or await call_back(source_ip, port, client_pubkey, own_pubkey))


# ---------------------------------------------------------------------------
# The relays that prove a client's voucher
# ---------------------------------------------------------------------------

async def voucher_holder(session, ip: str, port: int, client_pubkey: str,
                         invite: Optional[str] = None) -> Optional[str]:
    """The pubkey of the relay at (ip, port) when it holds `client_pubkey`'s
    voucher for itself, still valid — else None: a black-hole impostor, a
    released or dead relay, the client itself (direct-path territory).
    Asked by the client's invite (a sender, which knows its friend by it) or
    by its key (a relay's count; a relay older than RELAY-ADMIT-1 answers
    no such question and is not counted — the count fails open)."""
    from desktop.node_identity import verify_signature
    channel = peer_auth.pinned_ssl_context()
    at = addrs.fmt_addr(ip, port)
    try:
        async with session.get(f"https://{at}/health", ssl=channel, allow_redirects=False) as r:
            node_id = (await wire.read_json(r, VERIFY_CAP)).get("node_id", "")
        if (not isinstance(node_id, str) or not node_id
                or node_id.lower() != peer_auth.pinned_pubkey(channel)
                or node_id.lower() == client_pubkey.lower()):
            return None
        asked = f"invite={quote(invite)}" if invite else f"pubkey={client_pubkey.lower()}"
        async with session.get(f"https://{at}/api/relay/voucher?{asked}", ssl=channel,
                               allow_redirects=False) as r:
            if r.status != 200:
                return None
            v = await wire.read_json(r, VERIFY_CAP)
        until = int(v.get("until") or 0)
        if (str(v.get("client_pubkey", "")).lower() != client_pubkey.lower()
                or str(v.get("relay_pubkey", "")).lower() != node_id.lower()
                or until <= int(time.time())):
            return None
        if not verify_signature(voucher_payload(client_pubkey, node_id, until).encode("utf-8"),
                                bytes.fromhex(v.get("signature") or ""), client_pubkey):
            return None
        return node_id.lower()
    except Exception:
        return None


def _site(host: str) -> str:
    """The address a flood is counted by: an IPv4 address, an IPv6 /64 —
    one subscriber's network, whose 2^64 addresses are one."""
    host = addrs.canon_host(host)
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return host
    if ip.version == 6:
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return host


def _pick(endpoints: Iterable[tuple], limit: int) -> list[tuple]:
    """At most `limit` endpoints, one per address (an IPv6 /64) before a
    second of any — fifty ports of one address are one candidate until every
    other address had its turn."""
    by_host: "OrderedDict[str, list]" = OrderedDict()
    for ip, port in endpoints:
        by_host.setdefault(_site(ip), []).append((ip, port))
    picked: list[tuple] = []
    depth = 0
    while len(picked) < limit:
        layer = [ports[depth] for ports in by_host.values() if len(ports) > depth]
        if not layer:
            break
        picked.extend(layer[:limit - len(picked)])
        depth += 1
    return picked


async def proven_relays(endpoints: Iterable[tuple], client_pubkey: str, *,
                        invite: Optional[str] = None, skip: frozenset = frozenset(),
                        limit: int = VERIFY_MAX) -> list[tuple[str, tuple]]:
    """[(relay pubkey, (ip, port))] for every relay among `endpoints` that
    proves it holds `client_pubkey`'s voucher — one per key, in the order
    tried, keys in `skip` left out; asked by `invite` when given, else by
    the key (voucher_holder)."""
    import aiohttp
    picked = _pick(endpoints, limit)
    if not picked:
        return []
    async with aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(),
        timeout=aiohttp.ClientTimeout(total=VERIFY_TIMEOUT),
    ) as session:
        holders = await asyncio.gather(*(voucher_holder(session, ip, port, client_pubkey, invite)
                                         for ip, port in picked))
    proven: dict[str, tuple] = {}
    for holder, at in zip(holders, picked):
        if holder and holder not in skip and holder not in proven:
            proven[holder] = at
    return list(proven.items())


# ---------------------------------------------------------------------------
# The refusal
# ---------------------------------------------------------------------------

REACHABLE = "reachable"
TOO_MANY = "too_many_relays"
FRAME_TYPE = "relay_refused"


def refusal(reason: str, *, seen_at: Optional[str] = None, relays: Optional[int] = None) -> dict:
    """The body a refusal says — the stream's last frame (with `type`) and
    every later dial's 409 alike."""
    if reason == REACHABLE:
        body = {"error": f"This node reached you at {seen_at} — you need no relay.",
                "reason": reason, "seen_at": seen_at}
    else:
        body = {"error": f"{relays} other relays already carry you (three are enough) — "
                         f"this one stays free for a node that needs one.",
                "reason": reason, "relays": relays}
    body["retry_after"] = REFUSAL_TTL
    return body


# ---------------------------------------------------------------------------
# One relay surface's admissions
# ---------------------------------------------------------------------------

@dataclass(eq=False)
class _Slot:
    end: Callable[[dict], None]
    proven: frozenset                      # endpoints that proved the voucher at the last count
    unproven: "OrderedDict[tuple, None]" = field(default_factory=OrderedDict)   # oldest first
    counted_at: float = 0.0                # monotonic
    knock_at: Optional[tuple] = None       # (source ip, port) still to knock
    recount: bool = False
    ended: bool = False
    task: Optional[asyncio.Task] = field(default=None, repr=False)


class Admissions:
    """The checks of one relay surface, on its own loop (the peer surface's,
    where the DHT's alerts arrive too)."""

    def __init__(self, own_pubkey: Callable[[], str],
                 own_addresses: Callable[[], frozenset] = frozenset):
        self._own_pubkey = own_pubkey
        self.own_addresses = own_addresses
        self._slots: dict[str, _Slot] = {}
        # pubkey -> (monotonic until, the endpoints that proved at its last count)
        self._passed: "OrderedDict[str, tuple]" = OrderedDict()
        # pubkey -> (monotonic until, the refusal's body)
        self._refused: "OrderedDict[str, tuple]" = OrderedDict()
        self._checks = asyncio.Semaphore(CHECKS_AT_ONCE)

    # -- what the route reads and says ------------------------------------

    def refused(self, pubkey: str) -> Optional[dict]:
        """The refusal this key is remembered under, its `retry_after` what
        is left of it — or None. Read after the request's signature and
        before room: nobody without the key learns it."""
        held = self._refused.get(pubkey)
        if held is None:
            return None
        left = held[0] - time.monotonic()
        if left <= 0:
            del self._refused[pubkey]
            return None
        return dict(held[1], retry_after=max(1, math.ceil(left)))

    def opened(self, pubkey: str, source_ip: str, port: Optional[int],
               end: Callable[[dict], None]) -> None:
        """A voucher's slot opened for `pubkey` from `source_ip`, the client
        announcing `port` (None: it said none). `end(frame)` ends every stream
        of the key with that last frame."""
        slot = self._slots.get(pubkey)
        if slot is not None:
            # Another stream of the key (a reconnect, a second machine of the
            # account): the slot and its checks are the key's.
            slot.end = end
            return
        passed = self._passed.get(pubkey)
        if passed is not None and passed[0] <= time.monotonic():
            del self._passed[pubkey]
            passed = None
        slot = _Slot(end, passed[1] if passed else frozenset())
        self._slots[pubkey] = slot
        if passed is not None:
            return
        if port is None:
            self._pass(pubkey, slot)
        else:
            # Passed only once the knock is answered: a stream dropped
            # before it is knocked at its next dial.
            slot.knock_at = (source_ip, port)
            self._run(pubkey, slot)

    def closed(self, pubkey: str) -> None:
        """The key's last stream here ended: its slot is gone."""
        slot = self._slots.pop(pubkey, None)
        if slot is None:
            return
        slot.ended = True
        if slot.task is not None and slot.task is not asyncio.current_task():
            slot.task.cancel()

    def announced(self, pubkey: str, peers: Iterable[tuple]) -> None:
        """The DHT's replies to this node's announce of a client's key
        (DHTService.set_client_announcers_listener). An endpoint the key's
        counts have not met is a new announcer, and the key is counted again
        at once; one that did not prove the voucher when last counted is
        counted again too, at most every RECOUNT_MIN — a relay seen before
        its slot opened (or a ghost's address taken again) proves later. Only
        an internet address is an announcer: a reply naming one in the LAN
        or on loopback is dialled by nobody here."""
        slot = self._slots.get(pubkey)
        if slot is None or slot.ended:
            return
        peers = [p for p in peers if addrs.is_internet_vantage(p[0])]
        new = [p for p in peers if p not in slot.proven and p not in slot.unproven]
        again = (not new and any(p in slot.unproven for p in peers)
                 and time.monotonic() - slot.counted_at >= RECOUNT_MIN)
        if not new and not again:
            return
        for p in new:
            slot.unproven[p] = None
        while len(slot.unproven) > UNPROVEN_MAX:
            slot.unproven.popitem(last=False)
        slot.recount = True
        self._run(pubkey, slot)

    # -- the checks --------------------------------------------------------

    def _run(self, pubkey: str, slot: _Slot) -> None:
        if slot.task is None or slot.task.done():
            slot.task = asyncio.get_running_loop().create_task(self._work(pubkey, slot))

    async def _work(self, pubkey: str, slot: _Slot) -> None:
        try:
            while not slot.ended:
                if slot.knock_at is not None:
                    at, slot.knock_at = slot.knock_at, None
                    async with self._checks:
                        result = await knock(at[0], at[1], pubkey, self._own_pubkey(),
                                             self.own_addresses)
                    seen_at = addrs.fmt_addr(*at)
                    if result.reachable and not slot.ended:
                        logger.info("Relay: let %s… go — it answers at %s and needs no relay",
                                    pubkey[:8], seen_at)
                        self._refuse(pubkey, slot, refusal(REACHABLE, seen_at=seen_at))
                        return
                    if slot.ended:
                        return
                    self._pass(pubkey, slot)
                    logger.debug("Relay: %s… checked — %s at %s", pubkey[:8],
                                 "no answer" if result.reachable is False
                                 else f"no verdict from here ({result.error})", seen_at)
                elif slot.recount:
                    slot.recount = False
                    slot.counted_at = time.monotonic()
                    newest_first = list(reversed(slot.unproven)) + list(slot.proven)
                    async with self._checks:
                        holders = await proven_relays(newest_first, pubkey)
                    if slot.ended:
                        return
                    # This node's own endpoint proves too (a re-announce's
                    # replies hold it): settled, never counted.
                    own = self._own_pubkey().lower()
                    proven = [h for h, _ in holders if h != own]
                    slot.proven = frozenset(at for _, at in holders)
                    for at in slot.proven:
                        slot.unproven.pop(at, None)
                    if pubkey in self._passed:
                        self._passed[pubkey] = (self._passed[pubkey][0], slot.proven)
                    if len(proven) > MAX_OTHERS:
                        logger.info("Relay: let %s… go — %d other relays carry it "
                                    "(the bound is %d)", pubkey[:8], len(proven), MAX_OTHERS)
                        self._refuse(pubkey, slot, refusal(TOO_MANY, relays=len(proven)))
                        return
                    logger.debug("Relay: %s… checked — %d other relays", pubkey[:8], len(proven))
                else:
                    return
        except asyncio.CancelledError:
            raise
        except Exception as e:
            # A check that breaks keeps the slot: it fails open, as a count
            # that proves nobody does.
            logger.warning("Relay: the check of %s… failed: %s", pubkey[:8], e)

    def _pass(self, pubkey: str, slot: _Slot) -> None:
        """The key is checked here: its next dials for PASS_TTL knock no
        more, and count only announcers other than those that proved."""
        self._passed[pubkey] = (time.monotonic() + PASS_TTL, slot.proven)
        self._passed.move_to_end(pubkey)
        self._bound(self._passed)

    def _refuse(self, pubkey: str, slot: _Slot, body: dict) -> None:
        self._passed.pop(pubkey, None)
        self._refused[pubkey] = (time.monotonic() + REFUSAL_TTL, body)
        self._refused.move_to_end(pubkey)
        self._bound(self._refused)
        slot.ended = True
        slot.end(dict(body, type=FRAME_TYPE))

    @staticmethod
    def _bound(table: "OrderedDict[str, tuple]") -> None:
        """At most TABLE_MAX keys: the expired go first, then the oldest."""
        if len(table) <= TABLE_MAX:
            return
        now = time.monotonic()
        for key in [k for k, (until, _) in table.items() if until <= now]:
            del table[key]
        while len(table) > TABLE_MAX:
            table.popitem(last=False)
