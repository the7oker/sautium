"""Capability directory client — Ф16c, the generalization of master_hint.

When the DHT is dead (mobile carriers throttle UDP) every role — MB
search, slices, sync, relays — used to funnel onto the master through its
hint. Reachable volunteer nodes now list themselves in the Worker's
directory (address observed by the edge, port and capabilities inside the
node's signature, certificate required, single-use signatures), and a
bootstrapping client asks for K RANDOM fresh volunteers per capability.
The master stays a SEPARATE, LAST tier (master_hint) — that ordering is
the de-specialization.

Discovery, never trust: a hint is an address candidate. Health probes,
node_id checks, ban lists, per-artist slice signatures and the relay
voucher protocol judge it exactly like a DHT-found peer; a fake
registration costs the client one probe.

`fetch(cap)` is cached per capability (TTL, failure backoff) and blocking
— async callers run it in a thread. `Volunteer` is the volunteer side,
one rule for both runtimes (the launcher's P2PManager and a Docker node's
backend/main, since 2026-12-14 — before that a Docker node read the
directory and never listed itself); `register(...)` is its one request.
`capabilities(...)` is what a node offers strangers, the one rule its
listing here and its capability keys in the DHT both read (since 2026-12-14,
P2P-OFFER-1, B-440).
"""

import asyncio
import http.client
import json
import logging
import socket
import threading
import time
import urllib.parse
import urllib.request
from typing import Awaitable, Callable, List, Optional, Tuple

from desktop import tls_trust
from desktop.p2p import master_node

logger = logging.getLogger(__name__)

HINTS_TTL_S = 600.0
NEGATIVE_TTL_S = 60.0
FETCH_TIMEOUT_S = 6.0
CAPS = ("sync", "mbdump", "relay", "mbslices", "lbdump", "lbslices")
# The Worker keeps an entry 2 h (DIRECTORY_TTL_MS) and has no withdrawal:
# renewed hourly, and a registration it did not take asked again after
# RETRY_S (or its Retry-After), an entry outlives a renewal that failed, and
# a node gone, or with nothing left to offer, drops out on its own.
RENEW_S = 3600.0
RETRY_S = 900.0

_lock = threading.Lock()
_cache: dict = {}                  # cap → (nodes, fetched_at)
_failed_at: dict = {}              # cap → monotonic
_totals: dict = {}                 # cap → the distinct-network count the last fetch carried
# The last registration's timestamp. The Worker takes each signature once, and
# the signed message names the second: an entry asked again within its second
# (an offer that moved and moved back) would sign what it signed before.
_last_ts = 0


def _worker_url() -> str:
    from desktop.p2p.email_verify import VERIFY_WORKER_URL
    return VERIFY_WORKER_URL


def _get(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "Sautium/1.0",
                                               "Accept-Encoding": "identity"})
    with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT_S,
                                context=tls_trust.context()) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch(cap: str, force: bool = False, _get=None) -> List[Tuple[str, int, str]]:
    """[(host, port, pubkey)] of fresh volunteers for a capability —
    possibly empty. v4 slot preferred; a v6-only entry is still dialable
    (fmt_addr brackets it). The directory's `total` rides along (read back
    through total()): its fresh volunteers counted once per network (IPv4
    /24, IPv6 /48), never more than the reachable nodes — the floor the
    network-size estimate takes."""
    from desktop.p2p.master_node import master_configured
    if cap not in CAPS or not master_configured():
        return []
    now = time.monotonic()
    with _lock:
        if not force:
            hit = _cache.get(cap)
            if hit is not None and now - hit[1] < HINTS_TTL_S:
                return hit[0]
            if now - _failed_at.get(cap, -1e9) < NEGATIVE_TTL_S:
                return hit[0] if hit else []
        try:
            body = (_get or globals()["_get"])(f"{_worker_url()}/node-hints?cap={cap}")
        except Exception as e:
            logger.debug("node hints fetch failed for %s: %s", cap, e)
            _failed_at[cap] = now
            hit = _cache.get(cap)
            return hit[0] if hit else []
        nodes = []
        for n in (body.get("nodes") or []):
            host, port = n.get("host") or n.get("host6"), n.get("port")
            pubkey = str(n.get("pubkey") or "")
            if isinstance(host, str) and host and isinstance(port, int) and 0 < port < 65536:
                nodes.append((host, port, pubkey))
        _cache[cap] = (nodes, now)
        total = body.get("total")
        if isinstance(total, int) and total >= 0:
            _totals[cap] = total
        _failed_at.pop(cap, None)
        return nodes


def total(cap: str) -> Optional[int]:
    """The networks the directory's fresh volunteers for a capability sit
    in, as of the last fetch — None until a fetch has answered (or when the
    Worker predates the field)."""
    with _lock:
        return _totals.get(cap)


def registration_signature(sign: Callable[[bytes], bytes], port: int,
                           caps: List[str], ts: int) -> Tuple[str, List[str]]:
    caps = sorted(set(caps))
    message = f"sautium-directory:v1:{int(port)}:{','.join(caps)}:{int(ts)}"
    return sign(message.encode("utf-8")).hex(), caps


class Refused(Exception):
    """The Worker did not take a registration: its status and word, and the
    seconds it asked to be left (Retry-After) where it said."""

    def __init__(self, status: int, word: str, retry_after: Optional[float]):
        super().__init__(f"HTTP {status}: {word}")
        self.retry_after = retry_after


def _connect_ipv4(address, timeout, source_address=None) -> socket.socket:
    """socket.create_connection over the host's IPv4 addresses alone."""
    host, port = address
    error = None
    for *_, at in socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM):
        try:
            return socket.create_connection(at, timeout, source_address)
        except OSError as e:
            error = e
    raise error


def register(pubkey: str, sign: Callable[[bytes], bytes], port: int,
             caps: List[str]) -> None:
    """One signed registration (Volunteer's request), blocking — run in an
    executor. Raises Refused where the Worker said no, OSError or
    HTTPException where it was not reached.

    Over IPv4 alone: the Worker lists the address it sees the request come
    from, by its family, and both peer surfaces listen on IPv4 alone
    (sync_server, backend/main) — a dual-stack host's request over IPv6
    would list an address nothing answers at."""
    global _last_ts
    ts = _last_ts = max(int(time.time()), _last_ts + 1)
    sig, caps = registration_signature(sign, port, caps, ts)
    payload = json.dumps({"pubkey": pubkey.lower(), "port": int(port),
                          "capabilities": caps, "ts": ts, "signature": sig}).encode("utf-8")
    url = urllib.parse.urlsplit(f"{_worker_url()}/node-register")
    if url.scheme == "https":
        conn = http.client.HTTPSConnection(url.hostname, url.port, timeout=FETCH_TIMEOUT_S,
                                           context=tls_trust.context())
    else:                                   # a Worker on the loopback (wrangler dev, the tests')
        conn = http.client.HTTPConnection(url.hostname, url.port, timeout=FETCH_TIMEOUT_S)
    conn._create_connection = _connect_ipv4     # http.client's connect hook (api_client's too)
    try:
        conn.request("POST", url.path, payload, {
            "Content-Type": "application/json", "User-Agent": "Sautium/1.0",
            "Accept-Encoding": "identity"})
        resp = conn.getresponse()
        body = resp.read(65536)
    finally:
        conn.close()
    try:
        answer = json.loads(body)
    except ValueError:                      # an edge's page, not the Worker's word
        answer = None
    if not isinstance(answer, dict):
        answer = {}
    if resp.status == 200 and answer.get("registered") is True:
        return
    try:
        retry_after = float(resp.getheader("Retry-After") or "")
    except ValueError:
        retry_after = None
    raise Refused(resp.status, str(answer.get("error") or resp.reason), retry_after)


def capabilities(*, serving: bool, mb_dump: bool, mb_slices: bool, lb_dump: bool,
                 lb_slices: bool, relay: bool) -> List[str]:
    """What this node offers strangers, on both runtimes: what the directory
    lists it for (Volunteer) and the capability keys the DHT holds for it
    (DHTService.hold_offer, the keys it has: the dumps and relay) — one rule,
    read by both at every move of a switch or a holding (P2P-OFFER-1). While
    it passes on what it holds (`serving`: the sharing switch and
    sync.pass_on — every sync, slice and dump route answers 403 otherwise):
    sync, and per dump family the dump where it holds one, else its slices
    where it serves them. Relay while the owner's relay switch is on,
    whatever sharing says. Empty: nothing to offer."""
    caps = []
    if serving:
        caps.append("sync")
        if mb_dump:
            caps.append("mbdump")
        elif mb_slices:
            caps.append("mbslices")
        if lb_dump:
            caps.append("lbdump")
        elif lb_slices:
            caps.append("lbslices")
    if relay:
        caps.append("relay")
    return caps


class Volunteer:
    """The volunteer side, one rule for the launcher and a Docker node. A
    node is listed only while all of these hold:

    - it is not the master: the master publishes /master-hint, which clients
      keep as the LAST tier (the de-specialization), and the Worker refuses
      it;
    - it has an identity (`identity`, blocking: (pubkey hex, sign) or None);
    - its reachability verdict says reachable (`reachable(port)`: the
      master's call-back from an internet vantage, or a request from one,
      reached it) at `port`, the port peers dial — a verdict made at another
      port (a mapping lost or moved since) is no listing (B-441);
    - it has something to offer (`caps`: capabilities() — nothing while
      sharing and relaying are both off);
    - its peer surface answers there (`answers`, blocking: the gate its
      router's mapping asks too).

    `wake()` is asked at the events that change these — the verdict, which a
    mapping made or moved asks again, the identity made, the sharing and
    relay switches — and the entry is renewed hourly. The Worker keeps an
    entry 2 h and has no withdrawal: a node gone, no longer reachable or
    with nothing left to offer drops out at its entry's end, and one whose
    offer shrank is registered again with what is left. The same entry asked
    again within the hour is not sent, nor one the Worker did not take
    before its retry is due."""

    def __init__(self, *, identity: Callable[[], Optional[Tuple[str, Callable[[bytes], bytes]]]],
                 reachable: Callable[[int], bool], port: Callable[[], int],
                 caps: Callable[[], Awaitable[List[str]]], answers: Callable[[], bool]):
        self._identity = identity
        self._reachable = reachable
        self._port = port
        self._caps = caps
        self._answers = answers
        self._listed: Optional[tuple] = None        # (pubkey, port, caps) the Worker last took
        self._listed_at = float("-inf")
        self._refused: Optional[tuple] = None       # the entry it last did not take
        self._retry_at = float("-inf")
        self._said: Optional[tuple] = None          # what was last said at info
        self._wake: Optional[asyncio.Event] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def wake(self) -> None:
        """Ask again now — from any thread."""
        if self._wake is not None:
            self._loop.call_soon_threadsafe(self._wake.set)

    async def run(self) -> None:
        self._loop, self._wake = asyncio.get_running_loop(), asyncio.Event()
        while True:
            try:
                await self.step()
            except Exception as e:
                # a read that failed (the database, the key's file): asked again soon
                self._retry_at = time.monotonic() + RETRY_S
                logger.warning("directory: the look at this node's listing failed: %s", e)
            try:
                await asyncio.wait_for(self._wake.wait(), self._next_look())
            except asyncio.TimeoutError:
                pass
            self._wake.clear()

    def _next_look(self) -> float:
        """Seconds to the look no event asks for: the hour's renewal, or the
        retry of what the Worker did not take where that comes first."""
        now = time.monotonic()
        due = [d for d in (self._listed_at + RENEW_S - now, self._retry_at - now) if d > 0]
        return min(due, default=RENEW_S)

    def _say(self, said: tuple, message: str, *args) -> None:
        logger.log(logging.DEBUG if said == self._said else logging.INFO, message, *args)
        self._said = said

    async def step(self) -> bool:
        """One look: True where the Worker took a registration now."""
        port = self._port()
        if master_node.is_master() or not self._reachable(port):
            return False
        loop = asyncio.get_running_loop()
        ident = await loop.run_in_executor(None, self._identity)
        if ident is None:
            return False
        pubkey, sign = ident
        caps = tuple(sorted(set(await self._caps())))
        if not caps:
            self._say(("nothing",), "directory: nothing to offer (nothing passed on, no "
                      "relaying) — not listed; an entry made before lapses within 2 h (the "
                      "directory has no withdrawal)")
            return False
        entry = (pubkey.lower(), port, caps)
        now = time.monotonic()
        if entry == self._listed and now - self._listed_at < RENEW_S:
            return False
        if entry == self._refused and now < self._retry_at:
            return False
        if not await loop.run_in_executor(None, self._answers):
            self._say(("silent", entry[1]), "directory: the peer surface does not answer at "
                      "port %d — not listed", entry[1])
            return False
        try:
            await loop.run_in_executor(None, register, pubkey, sign, entry[1], list(caps))
        except (Refused, OSError, http.client.HTTPException) as e:
            later = max(RETRY_S, (e.retry_after or 0.0) if isinstance(e, Refused) else 0.0)
            self._refused, self._retry_at = entry, time.monotonic() + later
            self._say(("refused", entry[1], str(e)), "directory: not listed at port %d (%s) — "
                      "asked again in %d min", entry[1], e, later // 60)
            return False
        self._listed, self._listed_at = entry, time.monotonic()
        self._refused, self._retry_at = None, float("-inf")
        self._say(entry, "directory: listed %s at port %d as %s", pubkey[:8], entry[1],
                  "+".join(caps))
        return True
