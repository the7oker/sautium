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
"""

import asyncio
import json
import logging
import threading
import time
import urllib.request
from typing import Awaitable, Callable, List, Optional, Tuple

from desktop import tls_trust
from desktop.p2p import master_node

logger = logging.getLogger(__name__)

HINTS_TTL_S = 600.0
NEGATIVE_TTL_S = 60.0
FETCH_TIMEOUT_S = 6.0
CAPS = ("sync", "mbdump", "relay", "mbslices", "lbdump", "lbslices")
# The Worker keeps an entry 2 h (DIRECTORY_TTL_MS): renewed hourly, an entry
# outlives one renewal that failed, and a node gone drops out on its own.
RENEW_S = 3600.0

_lock = threading.Lock()
_cache: dict = {}                  # cap → (nodes, fetched_at)
_failed_at: dict = {}              # cap → monotonic
_totals: dict = {}                 # cap → the distinct-network count the last fetch carried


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


def register(pubkey: str, sign: Callable[[bytes], bytes], port: int,
             caps: List[str]) -> bool:
    """One signed registration (Volunteer's request). Blocking — run in an
    executor. False on any refusal; the next step retries, so failures need
    no handling here."""
    ts = int(time.time())
    sig, caps = registration_signature(sign, port, caps, ts)
    payload = json.dumps({"pubkey": pubkey.lower(), "port": int(port),
                          "capabilities": caps, "ts": ts, "signature": sig}).encode("utf-8")
    req = urllib.request.Request(
        f"{_worker_url()}/node-register", data=payload, method="POST",
        headers={"Content-Type": "application/json", "User-Agent": "Sautium/1.0",
                 "Accept-Encoding": "identity"})
    try:
        with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT_S,
                                    context=tls_trust.context()) as resp:
            return bool(json.loads(resp.read().decode("utf-8")).get("registered"))
    except Exception as e:
        logger.debug("directory registration failed: %s", e)
        return False


def capabilities(*, mb_dump: bool, mb_slices: bool, lb_dump: bool, lb_slices: bool,
                 relay: bool) -> List[str]:
    """What a volunteer is listed for, on both runtimes: sync always; per dump
    family the dump where this node holds one, else its slices where it
    serves them; relay while the owner's switch is on."""
    caps = ["sync"]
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
    - it has an identity (`identity`: (pubkey hex, sign) or None);
    - its reachability verdict says reachable (`reachable`: the master's
      call-back from an internet vantage, or a request from one, reached it)
      at `port`, the port that verdict was made for and peers dial;
    - its peer surface answers there (`answers`, blocking: the gate its
      router's mapping asks too).

    `wake()` is asked at the events that change these — the verdict, which a
    mapping made or moved asks again, and the identity made — and the entry
    is renewed hourly: the Worker keeps it 2 h, so a node gone, or no longer
    reachable, drops out on its own (nothing is withdrawn). The same entry
    asked again within the hour is not sent."""

    def __init__(self, *, identity: Callable[[], Optional[Tuple[str, Callable[[bytes], bytes]]]],
                 reachable: Callable[[], bool], port: Callable[[], int],
                 caps: Callable[[], Awaitable[List[str]]], answers: Callable[[], bool]):
        self._identity = identity
        self._reachable = reachable
        self._port = port
        self._caps = caps
        self._answers = answers
        self._listed: Optional[tuple] = None        # (pubkey, port, caps) the Worker last took
        self._listed_at = float("-inf")
        self._said: Optional[tuple] = None          # what was last said at info
        self._wake: Optional[asyncio.Event] = None

    def wake(self) -> None:
        """Ask again now — on the loop `run` runs on."""
        if self._wake is not None:
            self._wake.set()

    async def run(self) -> None:
        self._wake = asyncio.Event()
        while True:
            try:
                await self.step()
            except Exception as e:
                # a read that failed (the database, the key's file): the next look asks again
                logger.warning("directory: the look at this node's listing failed: %s", e)
            due = self._listed_at + RENEW_S - time.monotonic()
            try:
                await asyncio.wait_for(self._wake.wait(), due if due > 0 else RENEW_S)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()

    def _say(self, said: tuple, message: str, *args) -> None:
        logger.log(logging.DEBUG if said == self._said else logging.INFO, message, *args)
        self._said = said

    async def step(self) -> bool:
        """One look: True where the Worker took a registration now."""
        if master_node.is_master() or not self._reachable():
            return False
        ident = self._identity()
        if ident is None:
            return False
        pubkey, sign = ident
        entry = (pubkey.lower(), self._port(), tuple(sorted(set(await self._caps()))))
        if entry == self._listed and time.monotonic() - self._listed_at < RENEW_S:
            return False
        loop = asyncio.get_running_loop()
        if not await loop.run_in_executor(None, self._answers):
            self._say(("silent", entry[1]), "directory: the peer surface does not answer at "
                      "port %d — not listed", entry[1])
            return False
        if not await loop.run_in_executor(None, register, pubkey, sign, entry[1], list(entry[2])):
            return False
        self._listed, self._listed_at = entry, time.monotonic()
        self._say(entry, "directory: listed %s at port %d as %s", pubkey[:8], entry[1],
                  "+".join(entry[2]))
        return True
