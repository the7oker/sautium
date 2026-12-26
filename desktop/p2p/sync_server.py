"""
aiohttp-based HTTP sync server for P2P data exchange.

Exposes the same endpoints as backend/routers/sync.py so that other
launchers can sync enrichment data from this node using the standard
SyncClient / BackendAPIClient.

Also serves chat endpoints for encrypted P2P messaging.

Runs in a background asyncio event loop thread alongside the DHT service.
"""

import asyncio
import hashlib
import json
import logging
import os
import threading
import time
import uuid
from contextlib import contextmanager
from functools import partial
from typing import Callable, Optional

import re

import psycopg2
import psycopg2.pool

from aiohttp import web

from desktop.p2p import (addrs, admission, chat_wire, contact_log, intake, lb_slice_queries,
                         mb_slice_queries, peer_auth, relay_admit, sync_queries, terms, wire,
                         witness)
from desktop.p2p.chat_wire import (FORWARD_ACK_TIMEOUT, RELAY_HEADER, delivery_payload,
                                 voucher_payload)
from desktop.p2p.wake_registry import WakeRegistry, valid_instance

logger = logging.getLogger(__name__)


_ACTION_RE = re.compile(r"^[a-z]+\.[a-z_]+$")     # an endpoint family, e.g. mb.slice


def _response_bytes(response) -> int:
    """Body size before the response is written (aiohttp's body_length is
    only known after write)."""
    body = getattr(response, "body", None)
    return len(body) if isinstance(body, (bytes, bytearray)) else 0


# Rate limiting: max requests per IP per minute
RATE_LIMIT_PER_MINUTE = 60
RATE_LIMIT_WINDOW = 60  # seconds
_BUCKET_ADDRS = 10_000

# MB search is limited RESOURCE-first, not identity-first: one IP can be a
# whole CGNAT of different people, so per-IP alone is both too coarse (it
# collectively throttles innocents — and pins them to the shared bucket,
# starving their SYNC) and too weak (an attacker has many IPs). The node's
# actual guarantee is the GLOBAL window — whoever asks, the node never
# serves more than this many searches a minute; the per-IP bucket stays as
# a secondary anti-scraper heuristic, SEPARATE from the main bucket so
# interactive search can never poison the sync protocol's budget. A 429
# just rotates the requester to the next node.
#
# Golden-age posture (Valerii, 2026-08-10): the per-IP cap sits HIGH — a
# CGNAT crowd of good actors must never feel it (per-IP throttling one
# node is simultaneously an attack on everyone sharing that IP); it only
# exists to stop one runaway scraper from eating the whole global window.
# The planned escalation once the network grows: per-node-identity limits
# where identity is made SCARCE at birth — a memory-hard task (Argon2id is
# already in the stack) for anonymous nodes, birth certificates for
# verified ones — never tighter IP math.
SEARCH_RATE_PER_IP = 60
SEARCH_RATE_GLOBAL = 120
# Slice requests node-wide, per family, on top of the per-address window —
# mirrors backend/p2p_app.py.
SLICE_RATE_GLOBAL = 300

# Max UUIDs per request (prevents memory/DB DoS)
MAX_UUIDS_PER_REQUEST = 10_000
# Elsewhere it takes a port whose last connections are not over yet, which a
# restarted listener needs. On Windows it takes one another program listens on
# with the same option, and its own back needs no option.
REUSE_ADDRESS = os.name == "posix"

# Pooled DB connections: one per busy executor thread, bounded.
DB_POOL_MAX = 32

# Token friendships accepted in any hour, all tokens together — sized for an
# announcement's newcomers, each of whom has mined its own identity proof.
TOKEN_FRIENDS_PER_HOUR = 600
# A nudge runs our pickup, a Worker request on our key's day of them, only
# when it names an open invite of ours — and at most this many times for one
# invite, whoever nudges with it.
NUDGE_PICKUPS_PER_INVITE = 3
# Forwarding caps — mirror backend/routers/peer_chat.py, keep in step (the
# stream caps live in desktop/p2p/wake_registry.py, which both import).
FORWARD_INFLIGHT_PER_SENDER = 10
# Peer-relay caps (Phase D) — mirror backend/routers/peer_chat.py.
# The cap counts FOREIGN clients (voucher-registered, not friends); it is
# adaptive: a full relay stops announcing Sautium-cap:relay, and if it then
# sees no OTHER relays in the DHT it grows the cap instead of letting the
# network starve (the check runs on the re-announce cadence, the signal is
# binary and the reaction one-sided — no oscillation).
RELAY_CAP_BASE = 20
RELAY_CAP_MAX = 100
RELAY_CAP_STEP = 20
# The voucher's lifetime (chat_wire.VOUCHER_TTL): the client re-issues on
# every (re)subscribe, so it only bounds how long a sender may trust a
# voucher from a relay whose client silently vanished mid-window.


class NoListener(RuntimeError):
    """The peer surface's TLS setup failed, so the port has no listener
    (SECURITY-PRE-RELEASE §6 F2, §8 Q5; BACKLOG B-108)."""


class SyncServer:
    """HTTP server that serves sync endpoints for peer-to-peer data exchange."""

    def __init__(self, db_dsn: str, port: int = 19000, node_id: str = "",
                 account_info: Optional[dict] = None,
                 backend_port: int = 0,
                 mb_serve: bool = True):
        self.db_dsn = db_dsn
        self.port = port
        self.node_id = node_id
        self.account_info = account_info  # {username, public_key_hex, invite_code}
        self._backend_port = backend_port
        self._mb_serve = mb_serve       # config mb_slice.serve: off, no MB dump is served
        self._dumps: tuple = (None, None)   # (MB, LB) dump versions served — read_dumps()
        self._chat_service = None  # set via set_chat_service()
        self._on_message_cb: Optional[Callable] = None
        self._pickup: Optional[Callable] = None
        self._nudge_pickups: dict[str, int] = {}     # an open invite's id → the pickups its nudges ran
        self._app: Optional[web.Application] = None
        self._runner: Optional[web.AppRunner] = None
        self._site: Optional[web.TCPSite] = None
        # Rate limiting state: per-address windows (requests, /health,
        # MB search) and the search's node-wide one
        self._request_counts: dict[str, list[float]] = {}
        self._health_counts: dict[str, list[float]] = {}
        self._search_counts: dict[str, list[float]] = {}
        self._search_global: list[float] = []
        self._slice_global: dict[str, list[float]] = {
            "/api/mb/slice": [], "/api/lb/slice": []}
        self._sharing = True          # the taking side: this node asks the network
        self._serving = True          # the passing-on side: it answers and offers
        self._sharing_checked = 0.0
        self._pool: Optional[psycopg2.pool.ThreadedConnectionPool] = None
        self._pool_lock = threading.Lock()
        self._gate = None          # identity_registry.IdentityGate, lazy
        self._gate_service = None  # gate_service.GateService, lazy
        self._pricer = None        # pricing.Pricer, lazy
        self._gate_mode = ("shadow", 0.0)   # (value, read-at) — user_settings p2p.gate_mode, cached
        self._contact_log = contact_log.ContactLog(
            self._db)
        # The witness record (desktop/p2p/witness.py) of this process: the
        # introductions and handshakes served here, and the probes the walk
        # and the slice cycles make (p2p_manager._peer_identity).
        self.witness = witness.Recorder(self._db, own_keys=self._own_keys)
        # Relay wake registry: who holds a stream here, per node of each key
        self._wake = WakeRegistry()
        # Peer-relay clients (Phase D): pubkey -> voucher record
        # {invite_code, until, signature}. In-memory on purpose — a relay
        # restart drops the registry and every client re-issues on
        # reconnect (their SSE died with us).
        self._relay_clients: dict[str, dict] = {}
        self._relay_cap = RELAY_CAP_BASE
        # Called with the invite code when a foreign client (un)subscribes —
        # p2p_manager wires these to DHT announce_client / withdraw_client.
        self._client_announce_cb: Optional[Callable] = None
        self._client_withdraw_cb: Optional[Callable] = None
        self._probe_last: dict[str, float] = {}
        # () -> this node's own public addresses (chat_client.public_addresses);
        # the manager's, once it has a router and a DHT to ask
        self.own_addresses: Callable[[], frozenset] = frozenset
        # The checks beside a voucher's slot (desktop/p2p/relay_admit.py);
        # p2p_manager hands it the DHT's replies to the client announces.
        self.admissions = relay_admit.Admissions(
            own_pubkey=lambda: (self.account_info or {}).get("public_key_hex", ""),
            own_addresses=lambda: self.own_addresses())
        # In-flight forwards awaiting a receipt: uuid -> (recipient, sender,
        # Future).
        # The ONLY state a relay holds for a forwarded message, and only
        # until the receipt arrives or the timeout fires.
        self._pending_acks: dict[str, tuple] = {}
        # Reachability: called on any inbound request from a non-LAN,
        # non-overlay address with the port its Host header names (None where
        # it names none) — definitive "we are reachable" there.
        self._inbound_cb: Optional[Callable] = None

    def set_inbound_cb(self, cb: Callable):
        """Attach the passive-reachability callback (p2p_manager)."""
        self._inbound_cb = cb

    def set_client_announce_cbs(self, announce: Callable, withdraw: Callable):
        """Attach DHT announce-on-behalf hooks (p2p_manager wires these to
        dht_service.announce_client / withdraw_client): each is called with
        the client's invite and key."""
        self._client_announce_cb = announce
        self._client_withdraw_cb = withdraw

    def relay_client_count(self) -> int:
        """Foreign (voucher-registered) clients currently subscribed."""
        return sum(1 for k in self._wake.keys() if k in self._relay_clients)

    def relay_has_room(self) -> bool:
        return self.relay_client_count() < self._relay_cap

    def adapt_relay_cap(self, other_relays_visible: bool) -> bool:
        """One adaptive-cap step (Валерій's design): a full relay that sees
        no OTHER relay in the DHT grows its cap instead of letting the
        network starve; a relay with room again, in a network that has
        relays, decays back toward the base. Existing clients are never
        shed by a cap change. Returns True when the cap changed."""
        clients = self.relay_client_count()
        if clients >= self._relay_cap and not other_relays_visible \
                and self._relay_cap < RELAY_CAP_MAX:
            self._relay_cap = min(self._relay_cap + RELAY_CAP_STEP,
                                  RELAY_CAP_MAX)
            logger.info("relay cap raised to %d (no other relays visible)",
                        self._relay_cap)
            return True
        if clients < RELAY_CAP_BASE and other_relays_visible \
                and self._relay_cap > RELAY_CAP_BASE:
            self._relay_cap = max(RELAY_CAP_BASE, clients)
            logger.info("relay cap decayed to %d", self._relay_cap)
            return True
        return False

    def _note_inbound(self, ip: Optional[str], host: Optional[str]) -> None:
        # The probe call-back's vantage rule, shared: LAN/loopback/link-local
        # prove nothing about internet reachability, neither does 100.64/10 —
        # a CGNAT/Tailscale overlay peer reaches us over its tunnel, not our
        # inbound port. The port it reached us at is the one its Host names.
        if not self._inbound_cb or not ip or not addrs.is_internet_vantage(ip):
            return
        try:
            self._inbound_cb(addrs.host_port(host))
        except Exception as e:
            logger.debug(f"inbound reachability callback failed: {e}")

    @staticmethod
    def _route_path(request: web.Request) -> str:
        """The path the gate judges a request by: the route aiohttp matched,
        in its canonical form — the path the handler is reached by, however
        the request-target spelled it. "" when no route matched (the answer
        is then the router's own 404 or 405)."""
        resource = request.match_info.route.resource
        return resource.canonical if resource is not None else ""

    @staticmethod
    async def _received(request: web.Request) -> bool:
        """Read the request's body whole — aiohttp keeps it for the handler —
        or False when it did not arrive by its deadline (wire.BODY_DEADLINE_S,
        wire.BODY_RATE: the Docker surface's). aiohttp closes a connection
        whose head is late, never one whose body is."""
        length = min(request.content_length or request.client_max_size, request.client_max_size)
        try:
            async with asyncio.timeout(wire.BODY_DEADLINE_S + length / wire.BODY_RATE):
                await request.read()
            return True
        except TimeoutError:
            return False

    @web.middleware
    async def _inbound_middleware(self, request: web.Request, handler):
        self._note_inbound(request.remote, request.headers.get("Host"))
        timer = contact_log.RequestTimer()
        route_path = self._route_path(request)
        peer_pubkey = lane = None
        items = None
        gate_price = gate_status = None
        response = None
        try:
            # The per-address windows first: a request over its window costs
            # no body read, no signature check, no registry write and no
            # parse (mirrors backend/p2p_app.py, where the limiter is the
            # outermost middleware).
            ip = request.remote or "unknown"
            bucket = (self._search_counts if route_path == "/api/mb/search"
                      else self._health_counts if route_path == "/health"
                      else self._request_counts)
            if not (self._check_search_limit(ip) if bucket is self._search_counts
                    else self._admit(bucket, ip, RATE_LIMIT_PER_MINUTE)):
                response = self._rate_limited(request, ip, bucket)
                return response
            if route_path in self._slice_global and not self._admit(
                    self._slice_global, route_path, SLICE_RATE_GLOBAL):
                response = self._rate_limited(request, route_path, self._slice_global)
                return response
            if (request.content_length or 0) > request.client_max_size:
                response = self._json_response(request, {"error": "body too large"}, status=413)
                response.force_close()
                return response
            if route_path and not await self._received(request):
                response = self._json_response(
                    request, {"error": "body not received in time"}, status=408)
                response.force_close()
                return response
            if not peer_auth.is_identity_bound(route_path):
                response = await handler(request)
                return response
            peer_pubkey, status, lane, cert, refusal = await self._authenticate_peer(request)
            items = contact_log.request_items(route_path, await request.read())
            if refusal is not None:
                response = refusal
                return response
            request["peer_pubkey"] = peer_pubkey
            request["lane"] = lane
            action = contact_log.endpoint_family(route_path)
            pricer = self._price()
            gate_price = pricer.would_be(peer_pubkey or "", action, lane)
            payment = request.headers.get(admission.HDR_GATE)
            gate_result = None
            if payment:
                keys = await asyncio.get_event_loop().run_in_executor(
                    None, self._client_keys, peer_pubkey or "", request.remote) if peer_pubkey else None
                verdict = await self._admission().check_payment(payment, peer_pubkey, keys, action)
                gate_status = verdict.status
                if verdict.status not in ("ok", "none"):
                    headers = ({"Retry-After": str(verdict.retry_after)}
                               if verdict.retry_after else None)
                    response = self._json_response(
                        request, {"error": verdict.error, "detail": verdict.detail},
                        status=verdict.http_status, headers=headers)
                    return response
                gate_result = verdict.status
                request["gate"] = verdict
            elif pricer.mode() == "enforce" and gate_price > 0:
                # The market lane pays; a quote is one free GET away.
                gate_status = "required"
                response = self._json_response(request, {
                    "error": "gate_required", "price": gate_price,
                    "quote_url": f"/api/gate/quote?pubkey={peer_pubkey or ''}&action={action}",
                }, status=402)
                return response
            if cert is not None:
                # After the gate's verdict: an unpaid flood must not fill the
                # day's `introduced` ceiling once the gate is armed.
                await asyncio.get_event_loop().run_in_executor(
                    None, self.witness.note, cert, "introduced", peer_pubkey)
            response = await handler(request)
            if peer_pubkey is not None:
                response.headers[peer_auth.HDR_IDENTITY] = status
                response.headers[peer_auth.HDR_LANE] = lane
            if gate_result:
                response.headers[admission.HDR_GATE_RESULT] = gate_result
            return response
        except web.HTTPException as e:
            response = e
            raise
        except OSError as e:
            # The connection's loss the request's payload was ended with
            # (aiohttp's RequestHandler.connection_lost): the client left
            # mid-body. Anyone who can reach the port can cause it, unsigned:
            # a line at debug, and an answer nobody reads.
            if e is not request.content.exception():
                raise
            logger.debug("%s %s from %s: the client left mid-body", request.method, route_path,
                         request.remote)
            response = self._json_response(request, {"error": "request body not received"}, status=400)
            return response
        finally:
            wall_ms, cpu_ms = timer.elapsed_ms()
            self._contact_log.record(
                endpoint=contact_log.endpoint_family(route_path),
                status=getattr(response, "status", 500),
                wall_ms=wall_ms, cpu_ms=cpu_ms, pubkey=peer_pubkey,
                addr=request.remote, lane=lane,
                bytes_in=request.content_length or 0,
                bytes_out=_response_bytes(response),
                items=items,
                gate_price=gate_price, gate_status=gate_status)

    async def _authenticate_peer(self, request: web.Request):
        """Wire format v1 (peer_auth.py): an unsigned request is the
        anonymous lane; a signed one is checked against OUR pubkey, then
        the identity registry decides stranger vs identity lane; the
        introduction header is recorded (never evaluated here — lazy).
        Returns (pubkey|None, status|None, lane, introduced certificate|None,
        refusal_response|None)."""
        own = (self.account_info or {}).get("public_key_hex", "")
        body = await request.read()          # cached by aiohttp; b"" for GET
        if not own:
            return None, None, peer_auth.LANE_ANONYMOUS, None, None
        pubkey, err = peer_auth.verify_request(
            request.headers, own, request.method, request.raw_path, body)
        if err is not None:
            return None, None, None, None, self._json_response(
                request, {"error": err}, status=403)
        if pubkey is None:
            return None, None, peer_auth.LANE_ANONYMOUS, None, None

        bundle = None
        raw_bundle = request.headers.get(peer_auth.HDR_CERT)
        if raw_bundle:
            from desktop.p2p.birth_cert import verify_certificate
            bundle = peer_auth.decode_cert_bundle(raw_bundle)
            if (bundle is None or not verify_certificate(bundle["cert"])
                    or bundle["cert"].get("pubkey", "").lower() != pubkey):
                return None, None, None, None, self._json_response(
                    request, {"error": "identity certificate invalid"}, status=400)
        cert = bundle["cert"] if bundle is not None else None

        from desktop.p2p import identity_registry
        addr = request.remote

        def _registry():
            with self._db() as conn:
                if identity_registry.is_banned(conn, pubkey):
                    return "banned", None
                if bundle is not None:
                    row = identity_registry.observe(
                        conn, bundle["cert"], proof=bundle["proof"], addr=addr)
                else:
                    row = identity_registry.touch(conn, pubkey, addr)
                return None, row

        try:
            banned, row = await asyncio.get_event_loop().run_in_executor(None, _registry)
        except Exception as e:
            logger.warning(f"identity registry unavailable: {e}")
            return pubkey, "unknown", peer_auth.LANE_STRANGER, cert, None
        if banned or (row is not None and row["status"] == "failed"):
            return None, None, None, None, self._json_response(
                request, {"error": "identity banned"}, status=403)
        status = row["status"] if row is not None else "unknown"
        return pubkey, status, identity_registry.lane_for(row, signed=True), cert, None

    def set_chat_service(self, chat_service, on_message_cb: Callable = None):
        """Attach chat service for handling chat endpoints."""
        self._chat_service = chat_service
        self._on_message_cb = on_message_cb

    def set_pickup(self, pickup: Callable) -> None:
        """The manager's pickup of our accepted invites (a coroutine
        function) — what a peer's nudge runs."""
        self._pickup = pickup

    def _admission(self):
        """The admission gate of this surface (dormant: price 0). Lazy — the
        asyncio semaphore inside must be born on the serving loop."""
        if self._gate_service is None:
            from desktop.node_identity import get_private_key_raw, sign_message
            from desktop.p2p import gate_service, identity_registry

            def evidence(pubkey: str, reason: str) -> None:
                with self._db() as conn:
                    identity_registry.mark_failed(conn, pubkey, None, reason)

            from desktop.p2p import load_meter
            meter = load_meter.current()
            self._gate_service = gate_service.GateService(
                self.account_info.get("public_key_hex", ""), sign_message,
                admission.derive_gate_secret(get_private_key_raw()),
                conn_factory=self._db,
                on_evidence=evidence, meter=meter,
                verify_concurrency=1 if (meter is not None and meter.profile == "lite") else 2)
        return self._gate_service

    def _read_gate_mode(self) -> str:
        """user_settings['p2p.gate_mode'] (off|shadow|enforce), cached 10 s
        like the sharing flag; unreadable → shadow (never enforce by accident)."""
        value, at = self._gate_mode
        now = time.time()
        if now - at < 10.0:
            return value
        mode = "shadow"
        try:
            with self._db() as conn, conn.cursor() as cur:
                cur.execute("SELECT value FROM user_settings WHERE key = 'p2p.gate_mode'")
                row = cur.fetchone()
                if row and isinstance(row[0], str):
                    mode = row[0]
        except Exception as e:
            logger.debug("gate mode unreadable (%s) — shadow", e)
        self._gate_mode = (mode, now)
        return mode

    def _price(self):
        """The pricer of this surface (base × load × siege), lazy; installed
        as the process singleton so diagnostics can read it."""
        if self._pricer is None:
            from functools import partial
            from desktop.p2p import load_meter, pricing, similarity
            index = similarity.current() or similarity.install(
                similarity.SimilarityIndex(self._db))
            self._pricer = pricing.install(pricing.Pricer(
                load_meter.current(), costs=self._contact_log.costs, mode=self._read_gate_mode,
                sim_mult=index.sim_mult))
        return self._pricer

    def _lane_of(self, pubkey: str) -> str:
        """Registry lane for a signed requester (blocking — executor)."""
        from desktop.p2p import identity_registry
        try:
            with self._db() as conn:
                return identity_registry.lane_for(identity_registry.get(conn, pubkey), signed=True)
        except Exception:
            return peer_auth.LANE_STRANGER

    def _client_keys(self, pubkey: str, addr: Optional[str]) -> list:
        """Exclusion keys for the pool: pubkey, subnet, and the email domain
        token when the registry knows this identity (blocking — executor)."""
        from desktop.p2p import gate_service, identity_registry
        domain = None
        try:
            with self._db() as conn:
                row = identity_registry.get(conn, pubkey)
                domain = row["email_domain_token"] if row else None
        except Exception as e:
            logger.debug("registry lookup for gate keys failed: %s", e)
        return gate_service.client_keys(pubkey, addr, domain)

    async def handle_gate_quote(self, request: web.Request) -> web.Response:
        """GET /api/gate/quote?pubkey=… — a free, O(1), signed, client-bound
        quote (wire format v1 § 4). Dormant → n = 0."""
        pubkey = (request.query.get("pubkey") or "").lower()
        try:
            if len(bytes.fromhex(pubkey)) != 32:
                raise ValueError
        except ValueError:
            return self._json_response(request, {"error": "invalid pubkey"}, status=400)
        if not self.account_info.get("public_key_hex"):
            return self._json_response(request, {"error": "gate unavailable"}, status=503)
        action = request.query.get("action") or ""
        if not _ACTION_RE.match(action):
            action = ""
        loop = asyncio.get_event_loop()
        keys = await loop.run_in_executor(None, self._client_keys, pubkey, request.remote)
        lane = await loop.run_in_executor(None, self._lane_of, pubkey)
        n = self._price().price(pubkey, action, lane)
        quote = await loop.run_in_executor(None, self._admission().quote, pubkey, keys, action, n)
        return self._json_response(request, quote)

    def _own_keys(self) -> frozenset:
        from desktop.node_identity import _identity_dir
        return witness.own_keys((self.account_info or {}).get("public_key_hex", ""),
                                _identity_dir())

    def _identity_gate(self):
        """Lazy: the asyncio semaphore inside must be born on the serving loop."""
        if self._gate is None:
            from desktop.p2p import identity_registry
            from desktop.p2p.birth_cert import verify_certificate
            self._gate = identity_registry.IdentityGate(self._db, verify_certificate)
        return self._gate

    @contextmanager
    def _db(self):
        """A pooled connection — a long-lived one per busy thread instead
        of a fresh one per request: a Windows PostgreSQL connect measured
        2 s on 2026-09-08, and a 3M-track peer's inventory is 48 requests.
        A connection that died under us (PostgreSQL restarted beneath the
        launcher) is discarded, never returned to the pool."""
        with self._pool_lock:
            if self._pool is None:
                self._pool = psycopg2.pool.ThreadedConnectionPool(
                    1, DB_POOL_MAX, self.db_dsn)
        conn = self._pool.getconn()
        broken = False
        try:
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute("SET timezone = 'UTC'")
            yield conn
        except (psycopg2.OperationalError, psycopg2.InterfaceError):
            broken = True
            raise
        finally:
            self._pool.putconn(conn, close=broken)

    def sharing_changed(self) -> tuple:
        """(taking, passing on) as they are now, past the cache — the owner
        just moved a switch (NOTIFY sautium_sharing), and serving follows at
        once too."""
        self._sharing_checked = 0.0
        return self._sharing_enabled(), self._serving

    def _sharing_enabled(self) -> bool:
        """The "P2P sharing" switch from Settings, the TAKING side: this node
        asks the network. Read with its second switch, "pass on what this
        node holds" (sync.pass_on; _serving_enabled) — the same pair the
        backend reads (routers/sync._switches). Cached briefly: one sync run
        fires many pulls. Unreadable settings fail closed."""
        now = time.time()
        if now - self._sharing_checked < 10.0:
            return self._sharing
        self._sharing_checked = now
        try:
            with self._db() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT key, value FROM user_settings "
                                "WHERE key IN ('sync.p2p_enabled', 'sync.pass_on')")
                    rows = dict(cur.fetchall())
                # Absent row means the default, which is on.
                self._sharing = bool(rows.get("sync.p2p_enabled", True))
                self._serving = self._sharing and bool(rows.get("sync.pass_on", True))
        except Exception as e:
            logger.warning("sharing flag unreadable (%s) — refusing to serve", e)
            self._sharing = self._serving = False
        return self._sharing

    def _serving_enabled(self) -> bool:
        """The PASSING-ON side: sharing on, and "pass on what this node
        holds" on. Peer endpoints have no login by design, so this is the
        only thing between "off" and a full inventory dump — a launcher must
        honour it exactly like the backend does."""
        self._sharing_enabled()
        return self._serving

    @staticmethod
    def _admit(bucket: dict, ip: str, limit: int) -> bool:
        """One request into `ip`'s window of `bucket`, or False when the
        window is full. Past _BUCKET_ADDRS addresses the stale entries go:
        a flood from many addresses must not grow the table for good."""
        now = time.time()
        stamps = [t for t in bucket.get(ip, ()) if now - t < RATE_LIMIT_WINDOW]
        if len(stamps) >= limit:
            bucket[ip] = stamps
            return False
        stamps.append(now)
        bucket[ip] = stamps
        if len(bucket) > _BUCKET_ADDRS:
            for k in [k for k, v in bucket.items() if not v or now - v[-1] >= RATE_LIMIT_WINDOW]:
                bucket.pop(k, None)
        return True

    def _check_search_limit(self, ip: str) -> bool:
        """MB-search budget: global window first (the node's hard spend
        ceiling), then a per-IP bucket separate from the main one."""
        now = time.time()
        self._search_global = [t for t in self._search_global
                               if now - t < RATE_LIMIT_WINDOW]
        if len(self._search_global) >= SEARCH_RATE_GLOBAL:
            return False
        if not self._admit(self._search_counts, ip, SEARCH_RATE_PER_IP):
            return False
        self._search_global.append(now)
        return True

    def _rate_limited(self, request: web.Request, ip: str,
                      bucket: Optional[dict] = None) -> web.Response:
        """The 429 for `ip`, with Retry-After = when the oldest stamp in
        its bucket leaves the window — the first moment a retry can
        succeed. A requester that reads it waits a minute at most instead
        of parking its work until its own timer (mirrors
        backend/p2p_app.py)."""
        stamps = (bucket if bucket is not None else self._request_counts).get(ip) or []
        wait = int(RATE_LIMIT_WINDOW - (time.time() - stamps[0])) + 1 if stamps else RATE_LIMIT_WINDOW
        wait = max(1, wait)
        return self._json_response(
            request, {"error": "rate limited", "retry_after": wait}, status=429,
            headers={"Retry-After": str(wait)})

    def _json_response(self, request: web.Request, data: dict,
                       status: int = 200,
                       headers: Optional[dict] = None) -> web.Response:
        """A small JSON answer, made on the loop — a bulk one is _answer's."""
        body, encoding = wire.render(data, "gzip" in request.headers.get("Accept-Encoding", ""))
        return self._encoded(body, encoding, status, headers)

    @staticmethod
    def _encoded(body: bytes, encoding: Optional[str], status: int = 200,
                 headers: Optional[dict] = None) -> web.Response:
        headers = {"Content-Type": "application/json", **(headers or {})}
        if encoding:
            headers["Content-Encoding"] = encoding
        return web.Response(body=body, status=status, headers=headers)

    async def _run_query(self, func, *args):
        """Run a blocking sync_queries function in the thread pool executor."""
        loop = asyncio.get_event_loop()

        def _with_conn():
            with self._db() as conn:
                return func(conn, *args)

        return await loop.run_in_executor(None, _with_conn)

    async def _answer(self, request: web.Request, func, *args, wrap=None) -> web.Response:
        """`func(conn, *args)`'s answer (`wrap` of it, when given), made in
        the executor with the query (wire.render): a bulk answer is tens of
        MB, and its JSON and gzip on the loop held every other peer's
        request meanwhile."""
        gzip_ok = "gzip" in request.headers.get("Accept-Encoding", "")

        def _work():
            with self._db() as conn:
                result = func(conn, *args)
            return wire.render(wrap(result) if wrap else result, gzip_ok)

        body, encoding = await asyncio.get_event_loop().run_in_executor(None, _work)
        return self._encoded(body, encoding)

    # -----------------------------------------------------------------------
    # Route handlers
    # -----------------------------------------------------------------------

    async def handle_health(self, request: web.Request) -> web.Response:
        """Health check endpoint. `mb_slices` is the replica inventory size —
        a dump-less node with verified blobs is a partial slice source, and
        requesters try those BEFORE dump nodes to spread the load —,
        `mb_slices_version` the newest dump among those blobs: a requester
        whose answers an event outran asks here only for what is later.
        `birth_cert` is this node's certificate, never its proof: a peer that
        dials it records the sighting (desktop/p2p/witness.py), and the
        Worker publishes every certificate anyway."""
        from desktop.p2p.birth_cert import served_certificate
        cert = served_certificate()
        serving = self._serving_enabled()
        if not serving:
            # A node that passes nothing on says nothing of what it holds
            # either: who it is, and that it does not serve.
            return self._json_response(request, {
                "status": "ok", "node_id": self.node_id, "type": "sautium-peer", "sharing": False,
                "birth_cert": (cert if cert is not None
                               and cert["pubkey"].lower() == self.node_id.lower() else None),
                "capabilities": sync_queries.CAPABILITIES, "holdings": None,
            })
        (mb_slices, mb_version), lb_dump, (lb_slices, lb_version) = \
            await asyncio.get_event_loop().run_in_executor(None, self._slice_counts)
        return self._json_response(request, {
            "status": "ok",
            "node_id": self.node_id,
            "type": "sautium-peer",
            "sharing": True,
            "birth_cert": (cert if cert is not None
                           and cert["pubkey"].lower() == self.node_id.lower() else None),
            "mb_dump": self.mb_dump_version(),
            "mb_slices": mb_slices,
            "mb_slices_version": mb_version,
            # The ListenBrainz family: the dump version this node serves
            # from, its re-serve inventory and the newest version in it —
            # a requester picks sources AND learns "newest known" from these.
            "lb_dump": lb_dump,
            "lb_slices": lb_slices,
            "lb_slices_version": lb_version,
            "capabilities": sync_queries.CAPABILITIES,
            # Version + counts of the holdings filter (None until built):
            # the asker prices fetching it against sending its own gaps.
            "holdings": sync_queries.holdings_summary(),
        })

    def _slice_counts(self) -> tuple:
        """What /health reports of the slices — read on an executor thread:
        each is a query (cached 60 s), and one waiting on a lock must never
        hold the event loop every other peer request runs on."""
        return self._mb_inventory(), self.lb_dump_version(), self._lb_inventory()

    def _mb_inventory(self) -> tuple:
        """The blobs this node may pass on (checked, or checkable when asked)
        and the newest version among them, cached 60 s — /health is probed
        often and the pair only needs to say "worth asking"."""
        now = time.time()
        if now - getattr(self, "_mb_inventory_at", 0) > 60:
            try:
                with self._db() as conn:
                    self._mb_inv = mb_slice_queries.slice_inventory(conn, self.node_id)
            except Exception:
                self._mb_inv = (0, None)
            self._mb_inventory_at = now
        return getattr(self, "_mb_inv", (0, None))

    def _own_slice_cert(self) -> Optional[tuple]:
        """This node's certificate and, for `pow`, its proof — what an entry of
        its own build carries."""
        from desktop.p2p.birth_cert import proof_path, served_certificate
        from desktop.p2p.identity_proof import served_proof
        cert = served_certificate()
        if cert is None or cert["pubkey"].lower() != self.node_id.lower():
            return None
        return cert, (served_proof(proof_path(), cert) if cert.get("method") == "pow" else None)

    async def _slice_refusal(self, request: web.Request) -> Optional[web.Response]:
        """A signed slice request from a key that carries a penalty on the
        slice lanes is refused with the evidence, so its owner can read why in
        the node's own diagnostics (desktop/p2p/slice_trust.refusal)."""
        from desktop.p2p import slice_trust
        pubkey = request.get("peer_pubkey")
        if not pubkey:
            return None

        def _read():
            with self._db() as conn:
                return slice_trust.refusal(conn, pubkey)
        refusal = await asyncio.get_event_loop().run_in_executor(None, _read)
        return self._json_response(request, refusal, status=403) if refusal else None

    def read_dumps(self) -> tuple:
        """The (MusicBrainz, ListenBrainz) dump versions this database serves
        slices from, read from the loaders' markers now (mb_slice_queries /
        lb_slice_queries.local_dump_available) — MusicBrainz's none where this
        node serves no MB dump (config mb_slice.serve). Read at the start and
        again at the event that changes them: a dump job's end or a dump's
        deletion (NOTIFY sautium_mb_dump, sautium_lb_sources — the backend
        loads while this server runs) and every LISTEN (re)connect, which
        would have missed one; /health, the slice and search routes, the DHT
        announce and the directory read what it read. Blocking — an
        executor's, or the start's."""
        with self._db() as conn:
            self._dumps = (mb_slice_queries.local_dump_available(conn) if self._mb_serve else None,
                           lb_slice_queries.local_dump_available(conn))
        return self._dumps

    def mb_dump_version(self) -> Optional[str]:
        return self._dumps[0]

    def lb_dump_version(self) -> Optional[str]:
        return self._dumps[1]

    def _lb_inventory(self) -> tuple:
        """(re-serve inventory size, newest version in it), cached 60 s."""
        now = time.time()
        if now - getattr(self, "_lb_inventory_at", 0) > 60:
            try:
                with self._db() as conn:
                    self._lb_inv = (lb_slice_queries.count_slice_blobs(conn, self.node_id),
                                    lb_slice_queries.max_blob_version(conn))
            except Exception:
                self._lb_inv = (0, None)
            self._lb_inventory_at = now
        return getattr(self, "_lb_inv", (0, None))

    async def handle_inventory(self, request: web.Request) -> web.Response:
        """POST /api/sync/inventory — what this node holds for these tracks."""

        if not self._serving_enabled():
            return self._json_response(
                request, {"error": "sharing disabled"}, status=403)

        body = await self._json_body(request)
        if body is None:
            return self._invalid(request)
        try:
            return await self._answer(request, sync_queries.get_inventory,
                                      wire.uuids(body, "track_uuids", MAX_UUIDS_PER_REQUEST))
        except wire.WireError as e:
            return self._json_response(request, {"error": str(e)}, status=400)
        except Exception as e:
            logger.error(f"Inventory query failed: {e}")
            return self._json_response(
                request, {"error": "internal error"}, status=500
            )

    async def handle_holdings(self, request: web.Request) -> web.Response:
        """GET /api/sync/holdings?have=<version> — the holdings filters
        (sync_queries.get_holdings): what this node holds, compressed, so a
        peer with millions of gaps tests them locally and asks the exact
        inventory only about the hits."""
        if not self._serving_enabled():
            return self._json_response(
                request, {"error": "sharing disabled"}, status=403)
        try:
            return await self._answer(request, sync_queries.get_holdings,
                                      request.query.get("have") or None)
        except Exception as e:
            logger.error(f"Holdings query failed: {e}")
            return self._json_response(
                request, {"error": "internal error"}, status=500
            )

    async def handle_pull(self, request: web.Request) -> web.Response:
        """POST /api/sync/pull/{category} — pull enrichment data."""

        if not self._serving_enabled():
            return self._json_response(
                request, {"error": "sharing disabled"}, status=403)

        category = request.match_info.get("category", "")
        handler = sync_queries.PULL_HANDLERS.get(category)
        if handler is None:
            return self._json_response(
                request, {"error": f"unknown category: {category}"}, status=404
            )

        body = await self._json_body(request)
        if body is None:
            return self._invalid(request)
        try:
            uuids = wire.uuids(body, "uuids", sync_queries.PULL_MAX_UUIDS)
        except wire.WireError as e:
            return self._json_response(request, {"error": str(e)}, status=400)
        # Its `authors` map carries this node's own certificate for the
        # records it authored.
        handler = partial(handler, own=self._own_slice_cert())
        if category in sync_queries.TERMS_GATED:
            # Answered only to a signed request whose terms statement checks
            # out against its key — one signature, no state (LEGAL-TERMS-1 § 4)
            version = terms.verified_version(request.headers.get(terms.HEADER),
                                             request.get("peer_pubkey"))
            if version is None:
                return self._json_response(
                    request, {"error": "a lyric vectors pull carries its asker's signed terms statement"},
                    status=403)
            handler = partial(handler, terms_version=version)

        try:
            return await self._answer(request, handler, uuids)
        except Exception as e:
            logger.error(f"Pull {category} failed: {e}")
            return self._json_response(
                request, {"error": "internal error"}, status=500
            )

    # -----------------------------------------------------------------------
    # Push-seeding (carry): the inverse direction of the pull protocol
    # -----------------------------------------------------------------------

    def _carry_budget(self) -> int:
        """How many foreign artists this node is willing to hold: none while
        the disk is short of room (intake.has_room). An absent row means
        nobody has touched the setting, not "no" — the default applies, same
        as it does when the backend reads it."""
        try:
            if not intake.has_room(self.db_dsn):
                return 0
            with self._db() as conn:
                return sync_queries.carry_budget(conn)
        except Exception as e:
            logger.warning("carry budget unreadable (%s) — not carrying", e)
            return 0

    async def handle_carry_offer(self, request: web.Request) -> web.Response:
        """POST /api/sync/offer — "here are the recordings I could give
        you"; we answer with OUR track uuids we actually want (carry v4).

        The round trip exists so a pusher never ships what we already hold
        or never cared about: 16 bytes per recording to ask, ~46 KB per
        track to send blind."""
        if not self._serving_enabled():
            return self._json_response(
                request, {"error": "sharing disabled"}, status=403)
        body = await self._json_body(request)
        if body is None:
            return self._invalid(request)
        try:
            recordings = wire.uuids(body, "recordings", MAX_UUIDS_PER_REQUEST)
        except wire.WireError as e:
            return self._json_response(request, {"error": str(e)}, status=400)

        budget = await asyncio.get_event_loop().run_in_executor(None, self._carry_budget)
        return await self._answer(request, sync_queries.wanted_tracks, recordings, budget,
                                  wrap=lambda wanted: {"wanted": wanted})

    async def handle_carry_filters(self, request: web.Request) -> web.Response:
        """GET /api/sync/carry-filters?known=<version>&held=<version> — what
        this node's answer to an offer would name, compressed, answered from
        the last build (sync_queries.carry_filters_answer); a 503 until the
        first is made."""
        if not self._serving_enabled():
            return self._json_response(
                request, {"error": "sharing disabled"}, status=403)
        try:
            body, encoding = await asyncio.get_event_loop().run_in_executor(
                None, sync_queries.carry_filters_answer, self._db,
                request.query.get("known") or None, request.query.get("held") or None,
                "gzip" in request.headers.get("Accept-Encoding", ""))
        except sync_queries.CarryFiltersPending:
            return self._json_response(request, {"error": "carry filters being built"},
                                       status=503, headers={"Retry-After": "120"})
        return self._encoded(body, encoding)

    async def handle_carry_push(self, request: web.Request) -> web.Response:
        """POST /api/sync/push/{category} — accept a pushed payload.

        Body is byte-for-byte what pull/{category} returns, so the peer
        serialises once and we verify through the ordinary import gate. A
        push is unsolicited, which is exactly why nothing here is trusted:
        every record must carry a seal that checks out, or the importer
        drops it."""
        ip = request.remote or "unknown"
        if not self._serving_enabled():
            return self._json_response(
                request, {"error": "sharing disabled"}, status=403)
        budget = await asyncio.get_event_loop().run_in_executor(None, self._carry_budget)
        if budget <= 0:
            return self._json_response(
                request, {"error": "not carrying"}, status=403)

        category = request.match_info.get("category", "").replace("-", "_")
        if category not in sync_queries.CARRY_CATEGORIES:
            return self._json_response(
                request, {"error": f"category not carryable: {category}"},
                status=404)
        raw = await request.read()

        from desktop.sync_client import import_pushed

        def _run():
            # Not wire.json_object: an item the database does not keep is
            # refused by itself (_import_items), its page's others are taken
            try:
                payload = wire.loads(raw)
            except ValueError:
                return None
            items = payload.get("items") if isinstance(payload, dict) else None
            if not isinstance(items, list) or len(items) > MAX_UUIDS_PER_REQUEST:
                return None
            return import_pushed(self.db_dsn, category, payload, budget,
                                 deliverer=request.get("peer_pubkey"), carried=self._carried)

        try:
            imported = await asyncio.get_event_loop().run_in_executor(None, _run)
        except Exception as e:
            logger.error(f"Carry push {category} failed: {e}")
            return self._json_response(
                request, {"error": "internal error"}, status=500)
        if imported is None:
            return self._json_response(
                request, {"error": "items must be a bounded list"}, status=400)
        if imported:
            logger.info("Carrying %d %s record(s) pushed by %s",
                        imported, category, ip)
            sync_queries.carry_filters_moved(self._db)
        return self._json_response(request, {"imported": imported})

    def _carried(self, cert: dict, author: str, via: str) -> None:
        """An author's certificate a peer's push carried: a `carried`
        sighting, delivered by the key that signed the push."""
        self.witness.note(cert, "carried", author, via)

    async def handle_mb_search(self, request: web.Request) -> web.Response:
        """GET /api/mb/search?q= — artist candidates from the FULL local dump.

        Serve capability is full-dump only: a replica holds mb_* rows just
        for already-fetched names, and searching that partial world would
        answer "not found" for names it simply never saw. Indexed-only
        matching (see mb_slice_queries.search_artists) keeps one query per
        human search cheap for the volunteer node. Budgeted separately
        from the main per-IP bucket — see SEARCH_RATE_* rationale."""
        if not self._serving_enabled():
            return self._json_response(
                request, {"error": "sharing disabled"}, status=403)
        if not self.mb_dump_version():
            return self._json_response(
                request, {"error": "no full dump"}, status=404)

        q = (request.query.get("q") or "").strip()
        if not mb_slice_queries.searchable(q):
            return self._json_response(
                request, {"error": "q must be 2..255 chars, or one of Han, kana or Hangul"}, status=400)

        try:
            artists = await self._run_query(
                mb_slice_queries.search_artists, q)
            return self._json_response(request, {"artists": artists})
        except Exception as e:
            logger.error(f"MB search failed: {e}")
            return self._json_response(
                request, {"error": "internal error"}, status=500
            )

    async def handle_mb_slice(self, request: web.Request) -> web.Response:
        """POST /api/mb/slice — per-name signed blobs (v4: the author's
        certificate rides each entry).

        A dump holder computes+signs+caches misses; a REPLICA (no dump,
        mb_slice_blobs only) answers only the blobs it checked against
        MusicBrainz in the last 30 days (desktop/p2p/slice_checks.servable)
        and lists the rest in `missing` — no 404: partially useful is
        useful, and the requester takes misses to the next candidate;
        ``min_version`` keeps an answer it has already from coming again.
        Blobs carry the ORIGINAL author's signature either way. A signer this
        node penalized is refused with the evidence."""

        if not self._serving_enabled():
            return self._json_response(
                request, {"error": "sharing disabled"}, status=403)
        refused = await self._slice_refusal(request)
        if refused is not None:
            return refused

        body = await self._json_body(request)
        if body is None:
            return self._invalid(request)
        names = body.get("names", [])

        sign_fn, author = None, ""
        if self.mb_dump_version():
            from desktop.node_identity import get_node_id, sign_message
            try:
                author = get_node_id()
                sign_fn = sign_message
            except Exception as e:
                logger.warning(f"MB slice signing unavailable: {e}")

        try:
            return await self._answer(request, mb_slice_queries.serve_slices,
                                      names, sign_fn, author, request.remote or "",
                                      self._own_slice_cert(), self.node_id, body.get("min_version"))
        except ValueError as e:
            return self._json_response(request, {"error": str(e)}, status=400)
        except mb_slice_queries.DumpBusy:
            return self._json_response(
                request, {"error": "dump_reloading"}, status=503
            )
        except Exception as e:
            logger.error(f"MB slice query failed: {e}")
            return self._json_response(
                request, {"error": "internal error"}, status=500
            )

    async def handle_lb_slice(self, request: web.Request) -> web.Response:
        """POST /api/lb/slice — per-artist-MBID signed ListenBrainz
        statistics blobs (v2: the author's certificate rides each entry).
        Same shape as the MB slice: a dump holder computes+signs+caches
        misses, a replica answers only the blobs it checked and lists the
        rest in `missing`; ``min_version`` keeps a stale cache from answering
        a requester that knows a newer dump exists. A signer this node
        penalized is refused with the evidence."""

        if not self._serving_enabled():
            return self._json_response(
                request, {"error": "sharing disabled"}, status=403)
        refused = await self._slice_refusal(request)
        if refused is not None:
            return refused

        body = await self._json_body(request)
        if body is None:
            return self._invalid(request)
        mbids = body.get("artist_mbids", [])
        min_version = body.get("min_version")

        sign_fn, author = None, ""
        if self.lb_dump_version():
            from desktop.node_identity import get_node_id, sign_message
            try:
                author = get_node_id()
                sign_fn = sign_message
            except Exception as e:
                logger.warning(f"LB slice signing unavailable: {e}")

        try:
            return await self._answer(request, lb_slice_queries.serve_slices,
                                      mbids, min_version, sign_fn, author, request.remote or "",
                                      self._own_slice_cert(), self.node_id)
        except ValueError as e:
            return self._json_response(request, {"error": str(e)}, status=400)
        except lb_slice_queries.DumpBusy:
            return self._json_response(
                request, {"error": "dump_reloading"}, status=503
            )
        except Exception as e:
            logger.error(f"LB slice query failed: {e}")
            return self._json_response(
                request, {"error": "internal error"}, status=500
            )

    # -----------------------------------------------------------------------
    # Chat handlers
    # -----------------------------------------------------------------------

    @staticmethod
    async def _json_body(request: web.Request) -> Optional[dict]:
        """The request's JSON object, or None for one wire.json_object
        refuses (mirror of backend/routers/peer_chat._json_body)."""
        try:
            return wire.json_object(await request.read())
        except wire.WireError:
            return None

    def _invalid(self, request: web.Request) -> web.Response:
        return self._json_response(request, {"error": "invalid JSON"}, status=400)

    @classmethod
    def _verify_peer_sig_bytes(cls, pubkey_hex: str, message: bytes, sig_hex: str) -> bool:
        return cls._verify_peer_sig(pubkey_hex, message.decode("utf-8"), sig_hex)

    @staticmethod
    def _verify_peer_sig(pubkey_hex: str, message: str, sig_hex: str) -> bool:
        from desktop.node_identity import verify_signature
        try:
            return verify_signature(message.encode("utf-8"),
                                    bytes.fromhex(sig_hex), pubkey_hex)
        except (ValueError, TypeError):
            return False

    def _mint_grant(self, token_id: str, rights: list, peer_pubkey: str) -> dict:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PrivateKey,
        )

        from desktop.node_identity import get_private_key_raw
        from desktop.p2p import invite_tokens
        key = Ed25519PrivateKey.from_private_bytes(get_private_key_raw())
        return invite_tokens.sign_grant(
            key, token_id, rights, peer_pubkey,
            self.account_info.get("public_key_hex", ""))

    def _mail_voucher(self, peer_pubkey: str) -> Optional[dict]:
        """The master's voucher for its Worker mailbox, for a key it takes
        mail from, or None — never on another node (mirror of
        backend/routers/peer_chat._mail_voucher)."""
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PrivateKey,
        )

        from desktop.node_identity import get_private_key_raw
        from desktop.p2p import identity_registry
        from desktop.p2p import master_node as role
        if not role.is_master() or not identity_registry.takes_mail_voucher(
                self._chat_service.db_conn(), peer_pubkey):
            return None
        key = Ed25519PrivateKey.from_private_bytes(get_private_key_raw())
        return chat_wire.make_mail_voucher(key.sign, peer_pubkey)

    async def _stream_mail_voucher(self, request: web.Request, pubkey: str) -> Optional[dict]:
        """The master's voucher on a friend's stream connect: its identity
        through the gate first when the gate has not verified it yet and the
        stream carries its certificate (a key new here since a rotation) —
        once, cached after (mirror of backend/routers/peer_chat)."""
        from desktop.p2p import master_node as role
        if not role.is_master():
            return None
        voucher = self._mail_voucher(pubkey)
        if voucher is None:
            bundle = peer_auth.decode_cert_bundle(request.headers.get(peer_auth.HDR_CERT) or "")
            if bundle is not None:
                admission = await self._identity_gate().admit(
                    pubkey, bundle["cert"], bundle["proof"], request.remote)
                if admission.status == "verified":
                    voucher = self._mail_voucher(pubkey)
        return voucher

    async def _witness_handshake(self, body: dict, peer_pubkey: str) -> None:
        """An accepted token or grant handshake is a sighting of the guest
        when it carried its certificate (desktop/p2p/witness.py) — the
        guest's signature was checked, the use was burned. Never the classic
        mutual-add path: signed since 2026-11-03, it carries no certificate,
        and a sighting there is not one of the channels witness.py counts.
        MIRRORS backend/routers/peer_chat._witness_handshake."""
        cert = body.get("birth_cert")
        if isinstance(cert, dict):
            await asyncio.get_event_loop().run_in_executor(
                None, self.witness.note, cert, "handshake", peer_pubkey)

    async def handle_chat_handshake(self, request: web.Request) -> web.Response:
        """POST /api/chat/handshake — exchange public keys for friend request.

        Three accept paths — MIRRORS backend/routers/peer_chat.chat_handshake,
        keep in step:
        - classic: mutual-add consent (we already added this peer);
        - token:   a live invite token auto-accepts; guest signature required
                   because this path bypasses the consent check;
        - grant:   recovery — our own past signature over their grant
                   replaces the friends row this device lost.
        """

        if not self.account_info or not self._chat_service:
            return self._json_response(
                request, {"error": "no account configured"}, status=503
            )

        body = await self._json_body(request)
        if body is None:
            return self._invalid(request)
        peer_pubkey = body.get("public_key_hex", "")
        peer_username = body.get("username", "")
        peer_invite = body.get("invite_code", "")
        if not all(isinstance(v, str) for v in (peer_pubkey, peer_username, peer_invite)):
            return self._invalid(request)

        if not peer_pubkey or not peer_invite:
            return self._json_response(
                request, {"error": "missing public_key_hex or invite_code"},
                status=400,
            )

        # Verify invite code matches public key
        from desktop.node_identity import verify_invite_code
        if not verify_invite_code(peer_invite, peer_pubkey):
            return self._json_response(
                request, {"error": "invite code mismatch"}, status=403
            )

        from desktop.p2p import invite_tokens

        presents = chat_wire.presented(body)
        if presents is None:
            return self._invalid(request)
        token_id, grant_in = presents
        own_invite = self.account_info.get("invite_code", "")
        own_pubkey = self.account_info.get("public_key_hex", "")

        # Token/grant paths bypass mutual-add — require a fresh signature.
        if token_id or grant_in:
            ts = body.get("ts")
            if not chat_wire.fresh(ts):
                return self._json_response(
                    request, {"error": "stale timestamp"}, status=403)
            label = "token_handshake" if token_id else "grant_handshake"
            tid = token_id or grant_in["token_id"]
            signed = f"{label}:{int(ts)}:{tid}:{own_invite}"
            if not self._verify_peer_sig(peer_pubkey, signed,
                                         body.get("signature", "")):
                return self._json_response(
                    request, {"error": "invalid signature"}, status=403)
        # The classic path too: nothing is read, written or answered for a
        # handshake its key did not sign, for this node, just now
        # (mirror of backend/routers/peer_chat._handshake).
        elif not chat_wire.handshake_signed(body, own_pubkey, self._verify_peer_sig_bytes):
            return self._json_response(
                request, {"error": "handshake signature required"}, status=403)

        def _refused():
            # One answer for a blocked key, an unknown one and a key that is
            # not the one a contact was made with: the status tells nothing
            # of who this node knows.
            return self._json_response(
                request, {"accepted": False, "error": "not accepted"}, status=403)

        friends = self._chat_service.get_friends()
        match = (next((f for f in friends if f["public_key_hex"] == peer_pubkey), None)
                 or next((f for f in friends if f["invite_code"] == peer_invite), None))
        if match and match.get("is_blocked"):
            return _refused()
        # A pending contact bound to a fingerprint answers to the key it
        # names alone, on every path: nothing is spent or written for
        # another one.
        if (match and match["public_key_hex"].startswith("pending:")
                and not chat_wire.binds(match.get("key_fingerprint"), peer_pubkey)):
            return _refused()
        resolved = (match if match
                    and match["public_key_hex"] == peer_pubkey else None)

        def _accept(grant_out=None):
            payload = {
                "accepted": True,
                "public_key_hex": own_pubkey,
                "username": self.account_info.get("username", ""),
                "invite_code": own_invite,
            }
            if grant_out:
                payload["grant"] = grant_out
            voucher = self._mail_voucher(peer_pubkey)
            if voucher:
                payload["mail_voucher"] = voucher
            return self._json_response(request, payload)

        conn = self._chat_service.db_conn()

        # -- idempotent re-accept: friendship already established -----------
        # The grant is signed with the snapshot the accept made and a token
        # id this node knows the friend by (invite_tokens.reaccept_terms),
        # never with what the guest presents now.
        if resolved is not None and (token_id or grant_in):
            tid, rights = invite_tokens.reaccept_terms(conn, resolved["id"], grant_in,
                                                       own_pubkey, peer_pubkey)
            self._chat_service.update_friend_last_seen(peer_pubkey)
            await self._witness_handshake(body, peer_pubkey)
            return _accept(self._mint_grant(tid, rights, peer_pubkey) if tid else None)

        if token_id:
            requires_cert = invite_tokens.token_requires_cert(conn, token_id)
            if requires_cert is None:
                return self._json_response(
                    request, {"error": "token invalid"}, status=403)
            if requires_cert:
                # Identity gate BEFORE the use is burned: certificate v2 +
                # (for method:pow) the mined proof, verified once and cached
                # in p2p_identities. "busy" is a 503 the guest's 15 s retry
                # loop absorbs; a forged proof bans the key.
                admission = await self._identity_gate().admit(
                    peer_pubkey, body.get("birth_cert") or {},
                    body.get("identity_proof"), request.remote)
                if admission.status != "verified":
                    headers = ({"Retry-After": str(admission.retry_after)}
                               if admission.retry_after else None)
                    return self._json_response(
                        request, {"error": admission.detail},
                        status=admission.http_status, headers=headers)
            # The hour's ceiling before the use is spent: a refusal burns
            # nothing of the token.
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT count(*) FROM friends WHERE source = 'token'"
                    " AND added_at > NOW() - INTERVAL '1 hour'")
                if cur.fetchone()[0] >= TOKEN_FRIENDS_PER_HOUR:
                    return self._json_response(
                        request, {"error": "token accept rate exceeded"},
                        status=429, headers={"Retry-After": "300"})
            tok = invite_tokens.consume_token(conn, token_id)
            if tok is None:
                return self._json_response(
                    request, {"error": "token invalid"}, status=403)

            fid = self._chat_service.add_friend(
                public_key_hex=peer_pubkey, invite_code=peer_invite,
                username=peer_username, source="token",
                source_token_id=token_id)
            invite_tokens.snapshot_rights(conn, fid, tok["rights"])
            if tok["welcome_message"]:
                self._chat_service.store_message(
                    fid, "out", tok["welcome_message"], delivered=True)
            self._chat_service.update_friend_last_seen(peer_pubkey)
            logger.info(f"Token handshake accepted from {peer_username} "
                        f"({peer_pubkey[:16]}...)")
            await self._witness_handshake(body, peer_pubkey)
            return _accept(self._mint_grant(token_id, tok["rights"],
                                            peer_pubkey))

        if grant_in:
            # Recovery: our own signature over their grant replaces the
            # friends row this device never had (or lost with the previous
            # device).
            if not invite_tokens.verify_grant(grant_in, own_pubkey):
                return self._json_response(
                    request, {"error": "invalid grant"}, status=403)
            if grant_in.get("guest_pubkey", "").lower() != peer_pubkey.lower():
                return self._json_response(
                    request, {"error": "grant subject mismatch"}, status=403)
            revoked = invite_tokens.token_revoked(conn, grant_in["token_id"])
            if revoked is True:
                return self._json_response(
                    request, {"error": "token revoked"}, status=403)
            # FK-safe: reference the token row only when it exists locally.
            src_tid = grant_in["token_id"] if revoked is not None else None
            fid = self._chat_service.add_friend(
                public_key_hex=peer_pubkey, invite_code=peer_invite,
                username=peer_username, source="token",
                source_token_id=src_tid)
            invite_tokens.snapshot_rights(conn, fid,
                                          grant_in.get("rights", []))
            self._chat_service.update_friend_last_seen(peer_pubkey)
            logger.info(f"Grant recovery accepted from {peer_username} "
                        f"({peer_pubkey[:16]}...)")
            await self._witness_handshake(body, peer_pubkey)
            return _accept(self._mint_grant(grant_in["token_id"],
                                            grant_in.get("rights", []),
                                            peer_pubkey))

        # -- classic path: mutual-add consent -------------------------------
        # A friend we hold under this key: presence, and the proof that it
        # knows our current key (it signed for it) — never its name or
        # invite string, which are ours to keep as they were made.
        if resolved is not None:
            self._chat_service.update_friend_last_seen(peer_pubkey)
            self._chat_service.set_bound_identity(resolved["id"], own_pubkey)
            return _accept()
        # The operator's own pending contact for this invite code, and only
        # that: a token stub resolves through our token handshake, and a
        # contact already made with another key gets no second row.
        if (match is None or not match["public_key_hex"].startswith("pending:")
                or match.get("join_token_id")):
            logger.info(
                f"Handshake refused from {peer_username} "
                f"({peer_pubkey[:16]}...) — no contact for this key")
            return _refused()
        self._chat_service.add_friend(
            public_key_hex=peer_pubkey,
            invite_code=peer_invite,
            username=peer_username,
        )
        # A successful handshake means the peer's launcher is up
        # and reachable right now — it's the cleanest passive
        # presence signal we have.
        self._chat_service.update_friend_last_seen(peer_pubkey)
        logger.info(
            f"Handshake accepted from {peer_username} "
            f"({peer_pubkey[:16]}...)"
        )
        return _accept()

    async def handle_chat_message(self, request: web.Request) -> web.Response:
        """POST /api/chat/message — receive an encrypted message."""

        if not self._chat_service:
            return self._json_response(
                request, {"error": "chat not available"}, status=503
            )

        body = await self._json_body(request)
        if body is None:
            return self._invalid(request)
        sender_pubkey = body.get("from_public_key", "")
        encrypted = body.get("encrypted", "")
        timestamp = body.get("timestamp", "")
        message_uuid = body.get("message_uuid", "")
        if not all(isinstance(v, str) for v in (sender_pubkey, encrypted, timestamp, message_uuid)):
            return self._invalid(request)

        if not sender_pubkey or not encrypted or not timestamp:
            return self._json_response(
                request, {"error": "missing fields"}, status=400
            )

        from desktop.p2p.chat_service import MAX_ENCRYPTED_CHARS
        if len(encrypted) > MAX_ENCRYPTED_CHARS:
            return self._json_response(
                request, {"error": "message too large"}, status=413
            )

        if self._chat_service.friend_for_key(sender_pubkey) is None:
            return self._json_response(
                request, {"error": "not permitted"}, status=403
            )
        from desktop.p2p import invite_tokens
        if not invite_tokens.friend_has_right(
                self._chat_service.db_conn(), sender_pubkey, "can_message"):
            return self._json_response(
                request, {"error": "not permitted"}, status=403
            )

        result = self._chat_service.handle_incoming(
            sender_pubkey, encrypted, timestamp,
            message_uuid=message_uuid or None,
        )

        if result is None:
            return self._json_response(
                request, {"error": "rejected"}, status=403
            )

        # Notify UI of new message
        if self._on_message_cb:
            try:
                self._on_message_cb(result)
            except Exception as e:
                logger.debug(f"Message callback error: {e}")

        # Wake backend SSE clients so receiver's UI updates instantly
        asyncio.ensure_future(self._wake_backend_sse())

        return self._json_response(request, {"status": "delivered"})

    async def handle_chat_history(self, request: web.Request) -> web.Response:
        """POST /api/chat/history — return conversation history for a friend.

        The requester sends their public key + Ed25519 signature to prove
        key ownership (prevents metadata leakage to third parties).

        Request:  {public_key_hex, signature, ts, nonce, after (optional cursor)}
          signature = Ed25519_sign(chat_wire.history_payload(ts, nonce, our key))
        Response: {messages: [{message_uuid, direction, encrypted, timestamp}],
                   next: cursor | null, more: bool} — one page
          (chat_wire.export_page), each `encrypted` an envelope
          (chat_wire.envelope); the requester asks after `next` while `more`.

        The timestamp bound (±chat_wire.TS_WINDOW) replaced the unbound nonce scheme —
        a captured signature used to replay forever. Hard cutover on both
        surfaces (backend/routers/peer_chat mirrors this).
        """

        if not self._chat_service:
            return self._json_response(
                request, {"error": "chat not available"}, status=503
            )

        body = await self._json_body(request)
        if body is None:
            return self._invalid(request)
        requester_pubkey = body.get("public_key_hex", "")
        signature_hex = body.get("signature", "")
        nonce = body.get("nonce", "")
        ts = body.get("ts")
        if not all(isinstance(v, str) for v in (requester_pubkey, signature_hex, nonce)):
            return self._invalid(request)

        if not requester_pubkey:
            return self._json_response(
                request, {"error": "missing public_key_hex"}, status=400
            )

        # Verify proof-of-possession: timestamp-bound signature
        if not signature_hex or not nonce:
            return self._json_response(
                request, {"error": "missing signature or nonce"}, status=400
            )
        if not chat_wire.fresh(ts):
            return self._json_response(
                request, {"error": "stale timestamp"}, status=403
            )
        if not self._verify_peer_sig_bytes(
                requester_pubkey,
                chat_wire.history_payload(int(ts), nonce,
                                          self.account_info.get("public_key_hex", "")),
                signature_hex):
            return self._json_response(
                request, {"error": "invalid signature"}, status=403
            )

        # Verify requester is a known friend
        friend = self._chat_service.friend_for_key(requester_pubkey)
        if not friend:
            return self._json_response(
                request, {"error": "not a friend"}, status=403
            )
        if friend.get("is_blocked"):
            return self._json_response(
                request, {"error": "blocked"}, status=403
            )

        from desktop.p2p import invite_tokens
        if not invite_tokens.friend_has_right(
                self._chat_service.db_conn(), requester_pubkey, "can_message"):
            return self._json_response(
                request, {"error": "not permitted"}, status=403
            )

        gzip_ok = "gzip" in request.headers.get("Accept-Encoding", "")

        def _page():
            # The pool's own connection: the chat service's one belongs to
            # the loop's thread.
            after = chat_wire.history_cursor(body.get("after"))
            with self._db() as conn:
                rows = chat_wire.export_rows(conn, friend["id"], after)
                page, out_ids, after, more = chat_wire.export_page(
                    rows, lambda row: self._chat_service.seal_exported(row, requester_pubkey), after)
                if out_ids:
                    chat_wire.mark_exported(conn, friend["id"], out_ids)
            return len(page), wire.render({"messages": page, "next": after, "more": more},
                                          gzip_ok)

        count, (payload, encoding) = await asyncio.get_event_loop().run_in_executor(None, _page)
        logger.info(f"History export for {friend.get('username', '?')}: {count} messages")
        return self._encoded(payload, encoding)

    async def handle_chat_key_rotation(
        self, request: web.Request
    ) -> web.Response:
        """POST /api/chat/key-rotation — a friend retired the key we know
        them by. MIRRORS backend/routers/peer_chat.chat_key_rotation.

        Every field comes out of the signed notice, never the body around
        it, and both the old key (continuity) and the new one (possession)
        must have signed it — node_identity.parse_rotation_notice. Applied
        at once: the old key vouching is the consent, the same one a
        password change on our side asks nobody for."""

        if not self._chat_service:
            return self._json_response(
                request, {"error": "chat not available"}, status=503
            )

        import base64
        try:
            body = await self._json_body(request)
            rotation_msg = base64.b64decode(body.get("rotation_message", ""))
            old_signature = bytes.fromhex(body.get("old_signature", ""))
            new_signature = bytes.fromhex(body.get("new_signature", ""))
        except (ValueError, TypeError, AttributeError):
            return self._json_response(
                request, {"error": "invalid JSON"}, status=400
            )

        from desktop.node_identity import parse_rotation_notice
        notice = parse_rotation_notice(rotation_msg, old_signature, new_signature)
        if notice is None:
            return self._json_response(
                request, {"error": "invalid signature"}, status=403
            )

        friend = self._chat_service.get_friend_by_public_key(notice["old_public_key"])
        if not friend:
            # Applied on an earlier delivery the sender never heard about —
            # 200, like the Docker mirror, so it stops offering this link.
            if self._chat_service.get_friend_by_public_key(notice["new_public_key"]):
                return self._json_response(request, {"status": "accepted"})
            return self._json_response(
                request, {"error": "unknown sender"}, status=404
            )

        self._chat_service.store_key_rotation(
            friend_id=friend["id"],
            old_public_key_hex=notice["old_public_key"],
            new_public_key_hex=notice["new_public_key"],
            new_invite_code=notice["new_invite_code"],
            rotation_message=rotation_msg,
            signature=old_signature,
        )
        self._chat_service.apply_key_rotation(friend["id"])
        logger.info(
            f"Key rotation applied for {friend.get('username', '?')}: "
            f"{notice['old_public_key'][:16]}… → {notice['new_public_key'][:16]}…"
        )
        return self._json_response(request, {"status": "accepted"})

    # -----------------------------------------------------------------------
    # Relay protocol: wake stream + reachability probe
    # (MIRRORS backend/routers/peer_chat.py — keep contracts in step)
    # -----------------------------------------------------------------------

    def close_relay_clients(self) -> None:
        """End every stream a voucher holds a slot on — the relay switch went
        off (mirror of backend/routers/peer_chat.close_relay_clients). The
        switch's cached reading is off from now: a client that subscribes
        again inside the cache's 10 s finds it so."""
        self._relay_on, self._relay_checked = False, time.time()
        for pubkey in list(self._relay_clients):
            self._wake.close(pubkey)

    def _relay_enabled(self) -> bool:
        """The relay switch (p2p.relay_enabled, default on), read through the
        cached settings reader the sharing switch uses."""
        now = time.time()
        if now - getattr(self, "_relay_checked", 0.0) >= 10.0:
            self._relay_checked = now
            try:
                with self._db() as conn, conn.cursor() as cur:
                    cur.execute("SELECT value FROM user_settings WHERE key = 'p2p.relay_enabled'")
                    row = cur.fetchone()
                self._relay_on = True if row is None else bool(row[0])
            except Exception as e:
                logger.warning("relay switch unreadable (%s) — not relaying", e)
                self._relay_on = False
        return self._relay_on

    async def _unverified_relay_client(self, request: web.Request, pubkey: str):
        """None for a verified identity, else the refusal to answer."""
        bundle = peer_auth.decode_cert_bundle(request.headers.get(peer_auth.HDR_CERT) or "")
        if bundle is None:
            return self._json_response(
                request, {"error": "identity certificate required"}, status=403)
        admission = await self._identity_gate().admit(
            pubkey, bundle["cert"], bundle["proof"], request.remote)
        if admission.status == "verified":
            return None
        headers = ({"Retry-After": str(admission.retry_after)}
                   if admission.retry_after else None)
        return self._json_response(request, {"error": admission.detail},
                                   status=admission.http_status, headers=headers)

    def ping_wake(self, pubkey: Optional[str] = None,
                  kind: str = "message") -> None:
        """Signal every stream of `pubkey` (of every key when None)."""
        self._wake.ping(pubkey, kind)

    def has_wake_streams(self) -> bool:
        return bool(self._wake.keys())

    async def handle_wake_stream(self, request: web.Request) -> web.Response:
        """GET /api/relay/wake-stream?pubkey=&ts=&sig=&instance=[&invite=
        &voucher_until=&voucher_sig=&port=] — SSE wake channel, one stream per
        node of a key (desktop/p2p/wake_registry.py); a voucher takes a relay
        slot, checked beside it (desktop/p2p/relay_admit.py)."""
        ip = request.remote or "unknown"
        if not self.account_info or not self._chat_service:
            return self._json_response(
                request, {"error": "relay not available"}, status=503)

        pubkey = request.query.get("pubkey", "")
        ts = request.query.get("ts", "")
        sig = request.query.get("sig", "")
        instance = request.query.get("instance", "")
        if not valid_instance(instance):
            return self._json_response(
                request, {"error": "invalid instance"}, status=400)
        # One spelling of a key: every table a stream touches is keyed by
        # it, and a refused key must not come back under its capitals.
        if not relay_admit.canonical_pubkey(pubkey):
            return self._json_response(
                request, {"error": "invalid pubkey"}, status=400)
        if not chat_wire.fresh(ts):
            return self._json_response(
                request, {"error": "stale timestamp"}, status=403)
        own_pubkey = self.account_info.get("public_key_hex", "")
        signed = f"wake_subscribe:{int(ts)}:{own_pubkey}:{pubkey}"
        if not self._verify_peer_sig(pubkey, signed, sig):
            return self._json_response(
                request, {"error": "invalid signature"}, status=403)

        # Admission (Phase D). A presented voucher is ALWAYS processed —
        # its signature authorizes the subscription and is the material
        # this relay hands to senders as proof of announce authority.
        # Friendship only waives the voucher's NECESSITY (the master-path
        # legacy): a friend-client that wants to be announced still sends
        # one. Gating on friendship first silently dropped exactly that —
        # two friendly launchers could never relay for each other.
        friend = self._chat_service.friend_for_key(pubkey)
        if friend and friend.get("is_blocked"):
            return self._json_response(
                request, {"error": "not a friend"}, status=403)
        voucher = None
        invite = request.query.get("invite", "")
        v_sig = request.query.get("voucher_sig", "")
        if invite and v_sig:
            try:
                v_until = int(request.query.get("voucher_until", ""))
            except ValueError:
                v_until = 0
            from desktop.node_identity import verify_invite_code
            if v_until <= int(time.time()):
                return self._json_response(
                    request, {"error": "voucher required"}, status=403)
            if not verify_invite_code(invite, pubkey):
                return self._json_response(
                    request, {"error": "invite does not match key"},
                    status=403)
            if not self._verify_peer_sig(
                    pubkey, voucher_payload(pubkey, own_pubkey, v_until),
                    v_sig):
                return self._json_response(
                    request, {"error": "invalid voucher"}, status=403)
            # A voucher is a slot of this node's relaying: only while the
            # switch is on. Off, a friend's stream is its chat stream, with
            # nothing announced for it; a stranger has none.
            relaying = self._relay_enabled()
            if friend is None and not relaying:
                return self._json_response(
                    request, {"error": "not relaying"}, status=403)
            # A key refused here lately meets its refusal again — after the
            # signature, so nobody without the key learns of it or causes
            # it, and before room and the gate, which it spends nothing of.
            # A stranger's is the 409; a friend's voucher is not honoured and
            # the friend has its chat stream, said so, as with the switch off
            # (mirror of backend/routers/peer_chat.wake_stream).
            refused = self.admissions.refused(pubkey) if relaying else None
            if refused is not None and friend is None:
                return self._json_response(
                    request, refused, status=409,
                    headers={"Retry-After": str(refused["retry_after"])})
            if relaying and refused is None:
                held = self._relay_clients.get(pubkey)
                if held is not None and held["invite_code"] != invite:
                    # The invite this relay announces for the key is the one
                    # its slot opened with: another spelling would be another
                    # DHT key.
                    return self._json_response(
                        request, {"error": "invite differs from the one announced here"},
                        status=403)
                if held is None and self.relay_client_count() >= self._relay_cap:
                    return self._json_response(
                        request, {"error": "relay full"}, status=429)
                if friend is None:
                    # A stranger's slot is for a verified identity — a
                    # certificate and its proof, checked once by the
                    # identity gate — never a bare key (mirror of
                    # backend/routers/peer_chat.wake_stream). Room first: a
                    # full relay spends no proof check.
                    refusal = await self._unverified_relay_client(request, pubkey)
                    if refusal is not None:
                        return refusal
                voucher = {"invite_code": invite, "until": v_until,
                           "signature": v_sig}
        elif not friend:
            return self._json_response(
                request, {"error": "voucher required"}, status=403)
        mail_voucher = await self._stream_mail_voucher(request, pubkey) if friend else None

        if voucher is not None:
            # Read again after the last wait: a refusal that landed meanwhile
            # ends this dial too, instead of a stream on a slot it ended.
            refused = self.admissions.refused(pubkey)
            if refused is not None and friend is None:
                return self._json_response(
                    request, refused, status=409,
                    headers={"Retry-After": str(refused["retry_after"])})
            if refused is not None:
                voucher = None
            elif pubkey not in self._relay_clients and not self.relay_has_room():
                # Room too: strangers whose identities were checked side by
                # side each found it before the wait. No await from here to
                # the slot.
                return self._json_response(
                    request, {"error": "relay full"}, status=429)
        sub = self._wake.register(pubkey, instance, ip)
        if sub is None:
            return self._json_response(
                request, {"error": "too many subscriptions"}, status=429)
        if voucher is not None:
            self._relay_clients[pubkey] = voucher
            if self._client_announce_cb:
                try:
                    self._client_announce_cb(voucher["invite_code"], pubkey)
                except Exception as e:
                    logger.warning("client announce failed: %s", e)
            self.admissions.opened(
                pubkey, ip, relay_admit.valid_port(request.query.get("port")),
                lambda frame: self._wake.close(pubkey, frame))

        headers = {"Content-Type": "text/event-stream", "Cache-Control": "no-cache",
                   "X-Accel-Buffering": "no"}
        if invite and v_sig and voucher is None:
            # A friend's voucher not honoured (the switch off, or the key
            # refused here): its chat stream, said so — a client that came
            # for a peer relay lets this one go.
            headers[RELAY_HEADER] = "off"
        if mail_voucher:
            headers[chat_wire.MAIL_VOUCHER_HEADER] = chat_wire.encode_mail_voucher(mail_voucher)
        resp = web.StreamResponse(headers=headers)
        await resp.prepare(request)
        try:
            await resp.write(b": connected\n\n")
            # Presence follows the friend row AS IT IS at bump time: the
            # UPDATE matches nothing for a voucher-only stranger, and a
            # friendship that appears while the stream is up starts
            # bumping at the next cycle, not at the next reconnect.
            self._chat_service.update_friend_last_seen(pubkey)
            cycles = 0
            while not sub.closed:
                try:
                    await asyncio.wait_for(sub.evt.wait(), timeout=15.0)
                    sub.evt.clear()
                    if sub.closed:
                        break
                    # A launcher relay issues no frames (support warrants
                    # come from the master alone).
                    _, envelopes, kinds = self._wake.drain(sub)
                    for envelope in envelopes:
                        frame = json.dumps(
                            {"type": "deliver", "envelope": envelope},
                            ensure_ascii=False)
                        await resp.write(
                            b"data: %s\n\n" % frame.encode("utf-8"))
                    for kind in kinds:
                        await resp.write(
                            b'data: {"type": "wake", "kind": "%s"}\n\n'
                            % kind.encode("ascii"))
                except asyncio.TimeoutError:
                    await resp.write(b": keepalive\n\n")
                cycles += 1
                if cycles >= 8:          # ~2 min — passive presence bump
                    self._chat_service.update_friend_last_seen(pubkey)
                    cycles = 0
            if sub.last_frame is not None:
                frame = json.dumps(sub.last_frame, ensure_ascii=False)
                await resp.write(b"data: %s\n\n" % frame.encode("utf-8"))
        except (ConnectionResetError, ConnectionError):
            pass  # subscriber went away — normal churn, not an error
        finally:
            # The announce lives exactly as long as the key holds a stream
            # here: a client we can no longer reach must not stay findable
            # through us, while a superseded stream, or one node of an
            # account leaving as another stays, must not withdraw it.
            if self._wake.unregister(pubkey, instance, sub):
                rec = self._relay_clients.pop(pubkey, None)
                if rec:
                    self.admissions.closed(pubkey)
                if rec and self._client_withdraw_cb:
                    try:
                        self._client_withdraw_cb(rec["invite_code"], pubkey)
                    except Exception as e:
                        logger.warning("client withdraw failed: %s", e)
        return resp

    async def handle_probe_connect(self, request: web.Request) -> web.Response:
        """POST /api/relay/probe-connect — connectability check, BT-tracker
        style: connect BACK to the request's source address (never a
        caller-supplied IP — no reflector) and confirm /health identity.
        A verdict exists only from an internet vantage: a source that is
        not globally routable gets `reachable: null` and spends no cooldown,
        and so does one behind this node's own router — known by its
        address, or by the call-back meeting this node's own key
        (mirrors backend/routers/peer_chat.py)."""
        if not self.account_info or not self._chat_service:
            return self._json_response(
                request, {"error": "relay not available"}, status=503)
        body = await self._json_body(request)
        if body is None:
            return self._invalid(request)
        pubkey = body.get("public_key_hex", "")
        port = relay_admit.valid_port(body.get("port", 0))
        ts = body.get("ts")
        sig = body.get("signature", "")
        if not isinstance(pubkey, str):
            return self._invalid(request)
        if not pubkey or port is None:
            return self._json_response(
                request, {"error": "missing fields"}, status=400)
        if not chat_wire.fresh(ts):
            return self._json_response(
                request, {"error": "stale timestamp"}, status=403)
        own_pubkey = self.account_info.get("public_key_hex", "")
        signed = f"probe_request:{int(ts)}:{own_pubkey}:{port}"
        if not self._verify_peer_sig(pubkey, signed, sig):
            return self._json_response(
                request, {"error": "invalid signature"}, status=403)
        friend = self._chat_service.friend_for_key(pubkey)
        if not friend or friend.get("is_blocked"):
            return self._json_response(
                request, {"error": "not a friend"}, status=403)

        source_ip = request.remote or ""
        # No verdict from a source that is no internet vantage — a call-back
        # from here would test the LAN or, for a node on this very host, our
        # own loopback — nor from one at our own public address, behind our
        # router: a call-back there lands on the router's forward of the
        # port, ours or nobody's. No cooldown spent: the prober's try
        # through our public address is the real one.
        unseen = relay_admit.no_vantage(source_ip, self.own_addresses)
        if unseen is not None:
            return self._json_response(request, relay_admit.probe_answer(unseen, source_ip, port))

        now = time.monotonic()
        last = self._probe_last.get(pubkey, 0)
        if now - last < relay_admit.PROBE_COOLDOWN:
            return self._json_response(
                request, {"error": "probe cooldown"}, status=429)
        self._probe_last[pubkey] = now
        if len(self._probe_last) > 10_000:   # bound the table under a flood
            for k in [k for k, v in self._probe_last.items()
                      if now - v > relay_admit.PROBE_COOLDOWN]:
                self._probe_last.pop(k, None)

        result = await relay_admit.call_back(source_ip, port, pubkey, own_pubkey)
        if result.same_router:
            # The call-back met this node itself: no probe was made of the
            # prober, so none is counted against it.
            if last:
                self._probe_last[pubkey] = last
            else:
                self._probe_last.pop(pubkey, None)
        return self._json_response(request, relay_admit.probe_answer(result, source_ip, port))

    # -----------------------------------------------------------------------
    # Relay protocol: forwarding
    #
    # The relay is a pure forwarder — it stores NOTHING. A sender that cannot
    # reach the recipient directly hands us the E2E envelope; we push it down
    # the recipient's already-open wake stream and hold the sender's request
    # until the recipient signs a receipt. No ack, no delivery: the message
    # stays queued at the sender and is retried.
    #
    # The receipt is the recipient's Ed25519 signature over the message uuid
    # and the ciphertext hash, so the SENDER verifies delivery — a relay
    # cannot forge it, and a relay that fabricates an envelope gets no
    # receipt because the forgery will not decrypt.
    #
    # MIRRORS backend/routers/peer_chat.py — keep the contracts in step.
    # -----------------------------------------------------------------------

    async def handle_relay_forward(self, request: web.Request) -> web.Response:
        """POST /api/relay/forward — forward one envelope to a connected
        recipient and return their signed receipt."""
        if not self.account_info or not self._chat_service:
            return self._json_response(
                request, {"error": "relay not available"}, status=503)
        body = await self._json_body(request)
        envelope = body.get("envelope") or {} if body is not None else None
        if not isinstance(envelope, dict):
            return self._invalid(request)
        sender = body.get("public_key_hex", "")
        recipient = body.get("to_public_key", "")
        ts = body.get("ts")
        sig = body.get("signature", "")
        message_uuid = envelope.get("message_uuid", "")
        encrypted = envelope.get("encrypted", "")
        if not all(isinstance(v, str) for v in (sender, recipient, sig, message_uuid, encrypted)):
            return self._invalid(request)
        if not (sender and recipient and message_uuid and encrypted
                and envelope.get("timestamp")):
            return self._json_response(
                request, {"error": "missing fields"}, status=400)

        from desktop.p2p.chat_service import MAX_ENCRYPTED_CHARS
        if len(encrypted) > MAX_ENCRYPTED_CHARS:
            return self._json_response(
                request, {"error": "message too large"}, status=413)
        if not chat_wire.fresh(ts):
            return self._json_response(
                request, {"error": "stale timestamp"}, status=403)
        ct_hash = hashlib.sha256(encrypted.encode("utf-8")).hexdigest()
        own_pubkey = self.account_info.get("public_key_hex", "")
        signed = (f"relay_forward:{int(ts)}:{own_pubkey}"
                  f":{message_uuid}:{ct_hash}")
        if not self._verify_peer_sig(sender, signed, sig):
            return self._json_response(
                request, {"error": "invalid signature"}, status=403)
        # Admission (Phase D): a friend may forward to anyone subscribed
        # here; a STRANGER may forward only to a voucher-registered client —
        # that is the whole point of being someone's relay, and the client's
        # E2E decrypt is what actually rejects mail from non-friends. A
        # blocked friend stays blocked on both paths.
        friend = self._chat_service.friend_for_key(sender)
        if friend and friend.get("is_blocked"):
            return self._json_response(
                request, {"error": "not a friend"}, status=403)
        if not friend and recipient not in self._relay_clients:
            return self._json_response(
                request, {"error": "not a friend"}, status=403)
        # The relay stamps the sender from the signature — a forwarded
        # envelope must never claim an authorship the signature does not back.
        envelope = dict(envelope, from_public_key=sender)

        inflight = sum(1 for _, s, _ in self._pending_acks.values() if s == sender)
        if inflight >= FORWARD_INFLIGHT_PER_SENDER:
            return self._json_response(
                request, {"error": "too many forwards in flight"}, status=429)

        future = asyncio.get_event_loop().create_future()
        self._pending_acks[message_uuid] = (recipient, sender, future)
        try:
            # Every node of the recipient's account gets the envelope; the
            # first receipt answers.
            refused = self._wake.queue_envelope(recipient, envelope)
            if refused == "not connected":
                # Tell the sender immediately rather than burning the
                # timeout: "not connected" is an answer, and it keeps the
                # message queued.
                return self._json_response(
                    request, {"error": "recipient not connected"}, status=409)
            if refused:
                return self._json_response(
                    request, {"error": "recipient busy"}, status=429)
            try:
                ack = await asyncio.wait_for(future, timeout=FORWARD_ACK_TIMEOUT)
            except asyncio.TimeoutError:
                return self._json_response(
                    request, {"delivered": False, "reason": "no ack"})
        finally:
            if self._pending_acks.get(message_uuid, (None, None, None))[2] is future:
                del self._pending_acks[message_uuid]

        logger.info("Relayed %s… from %s… to %s…", message_uuid[:8],
                    sender[:8], recipient[:8])
        return self._json_response(request, {"delivered": True, "ack": ack})

    async def handle_relay_voucher(self, request: web.Request) -> web.Response:
        """GET /api/relay/voucher?invite= | ?pubkey= — prove our authority to
        relay for a client, asked by its invite (a sender) or its key (another
        relay's count, relay_admit). The sender verifies the CLIENT's signature over
        {client_pubkey, our_pubkey, until}; we cannot forge it, so a
        black-hole impostor announcing someone else's invite has nothing to
        answer with here — and the sender drops the candidate."""
        invite = request.query.get("invite", "")
        key = request.query.get("pubkey", "")
        for pubkey, rec in self._relay_clients.items():
            if (pubkey == key) if key else (rec["invite_code"] == invite):
                answer = {
                    "client_pubkey": pubkey,
                    "relay_pubkey":
                        (self.account_info or {}).get("public_key_hex", ""),
                    "until": rec["until"],
                    "signature": rec["signature"],
                }
                if not key:
                    # Asked by key, the invite is not said: a key is known to
                    # every node it synced with, its invite names its user.
                    answer["invite_code"] = rec["invite_code"]
                return self._json_response(request, answer)
        return self._json_response(
            request, {"error": "no such client"}, status=404)

    async def handle_relay_ack(self, request: web.Request) -> web.Response:
        """POST /api/relay/ack — the recipient's signed receipt."""
        if not self._chat_service:
            return self._json_response(
                request, {"error": "relay not available"}, status=503)
        body = await self._json_body(request)
        if body is None:
            return self._invalid(request)
        pubkey = body.get("public_key_hex", "")
        message_uuid = body.get("message_uuid", "")
        ct_hash = body.get("ciphertext_sha256", "")
        sig = body.get("signature", "")
        if not all(isinstance(v, str) for v in (pubkey, message_uuid, ct_hash, sig)):
            return self._invalid(request)
        if not (pubkey and message_uuid and ct_hash and sig):
            return self._json_response(
                request, {"error": "missing fields"}, status=400)
        if not self._verify_peer_sig(
                pubkey, delivery_payload(message_uuid, ct_hash), sig):
            return self._json_response(
                request, {"error": "invalid signature"}, status=403)
        # A receipt may come from a friend OR a voucher-registered client
        # (Phase D) — the real gate is below: the uuid must match a pending
        # forward addressed to exactly this pubkey.
        friend = self._chat_service.get_friend_by_public_key(pubkey)
        if friend and friend.get("is_blocked"):
            return self._json_response(
                request, {"error": "not a friend"}, status=403)
        if not friend and pubkey not in self._relay_clients:
            return self._json_response(
                request, {"error": "not a friend"}, status=403)

        entry = self._pending_acks.get(message_uuid)
        # The uuid must be one WE are waiting on, for THIS recipient — so a
        # receipt cannot be planted for someone else's forward.
        if entry is None or entry[0] != pubkey:
            return self._json_response(
                request, {"error": "no such forward"}, status=404)
        future = entry[2]
        if not future.done():
            future.set_result({
                "public_key_hex": pubkey, "message_uuid": message_uuid,
                "ciphertext_sha256": ct_hash, "signature": sig})
        return self._json_response(request, {"ok": True})

    async def handle_invite_accepted(self, request: web.Request) -> web.Response:
        """POST /api/chat/invite-accepted — a peer's nudge: it accepted one
        of our invites, so our pickup runs now (the manager's, one at a
        time) instead of at the next start or Friends screen. That is all a
        nudge does: it adds no friend and answers no identity — whoever the
        pickup adds is the acceptor its own signed statement names, and the
        nudger's next classic handshake finds that contact.

        Request: the classic handshake's signed body and `invite_id`, the id
        of the invite the nudger accepted — known to nobody but the Worker,
        this node and whoever holds the invite's token. The pickup runs only
        for one of this node's open invites, NUDGE_PICKUPS_PER_INVITE times
        at most.
        Response: {ok: true} for every nudge so signed, whether a pickup ran
        or not: a nudge tells nobody which invites this node has open."""

        if not self.account_info or self._pickup is None:
            return self._json_response(
                request, {"error": "no account configured"}, status=503
            )

        body = await self._json_body(request)
        if body is None:
            return self._invalid(request)
        peer_pubkey = body.get("public_key_hex", "")
        peer_invite = body.get("invite_code", "")

        if not isinstance(peer_pubkey, str) or not isinstance(peer_invite, str) \
                or not peer_pubkey or not peer_invite:
            return self._json_response(
                request, {"error": "missing fields"}, status=400
            )

        from desktop.node_identity import verify_invite_code
        if not verify_invite_code(peer_invite, peer_pubkey):
            return self._json_response(
                request, {"error": "invite code mismatch"}, status=403
            )
        # Signed by the key it names, for this node, just now — as the
        # classic handshake it follows (chat_wire.handshake_signed).
        if not chat_wire.handshake_signed(
                body, self.account_info.get("public_key_hex", ""), self._verify_peer_sig_bytes):
            return self._json_response(
                request, {"error": "handshake signature required"}, status=403)

        try:
            inviteid = str(uuid.UUID(str(body.get("invite_id"))))
        except ValueError:
            inviteid = None
        def under_cap() -> bool:
            return self._nudge_pickups.get(inviteid, 0) < NUDGE_PICKUPS_PER_INVITE

        loop = asyncio.get_event_loop()
        # The count is checked again after the database's answer, and taken
        # with no await between: nudges at once share the invite's three.
        if inviteid is not None and under_cap() \
                and await loop.run_in_executor(None, self._is_open_invite, inviteid) and under_cap():
            self._nudge_pickups[inviteid] = self._nudge_pickups.get(inviteid, 0) + 1
            try:
                await self._pickup()
            except Exception:
                # The pickup's own failure is this node's, for its log: the
                # nudge is answered as every other is.
                logger.exception("A nudge's pickup failed")
        return self._json_response(request, {"ok": True})

    def _is_open_invite(self, inviteid: str) -> bool:
        from desktop.p2p import email_verify
        with self._db() as conn:
            return email_verify.is_open_invite(conn, inviteid)

    async def _wake_backend_sse(self):
        """Tell the local backend to wake SSE clients (incoming message)."""
        if not self._backend_port:
            return
        import aiohttp as _aiohttp
        try:
            async with _aiohttp.ClientSession() as session:
                async with session.post(
                    f"http://127.0.0.1:{self._backend_port}/api/p2p/chat/wake",
                    timeout=_aiohttp.ClientTimeout(total=2),
                ):
                    pass
        except Exception:
            pass  # Fallback: DB NOTIFY will wake SSE eventually

    # -----------------------------------------------------------------------
    # Lifecycle
    # -----------------------------------------------------------------------

    def build_app(self) -> web.Application:
        """The peer surface's app: every route behind the inbound middleware."""
        app = web.Application(middlewares=[self._inbound_middleware])
        app.router.add_get("/health", self.handle_health)
        app.router.add_post("/api/sync/inventory", self.handle_inventory)
        app.router.add_get("/api/sync/holdings", self.handle_holdings)
        app.router.add_post(
            "/api/sync/pull/{category}", self.handle_pull
        )
        app.router.add_get("/api/sync/carry-filters", self.handle_carry_filters)
        app.router.add_post("/api/sync/offer", self.handle_carry_offer)
        app.router.add_post(
            "/api/sync/push/{category}", self.handle_carry_push)
        app.router.add_post("/api/mb/slice", self.handle_mb_slice)
        app.router.add_post("/api/lb/slice", self.handle_lb_slice)
        app.router.add_get("/api/mb/search", self.handle_mb_search)
        app.router.add_get("/api/gate/quote", self.handle_gate_quote)
        # Chat endpoints
        app.router.add_post(
            "/api/chat/handshake", self.handle_chat_handshake
        )
        app.router.add_post(
            "/api/chat/message", self.handle_chat_message
        )
        app.router.add_post(
            "/api/chat/history", self.handle_chat_history
        )
        app.router.add_post(
            "/api/chat/key-rotation", self.handle_chat_key_rotation
        )
        app.router.add_post(
            "/api/chat/invite-accepted", self.handle_invite_accepted
        )
        # Relay protocol (proxy-agnostic contract; this node = a relay
        # candidate once Phase D lands, the master serves it today)
        app.router.add_get(
            "/api/relay/wake-stream", self.handle_wake_stream
        )
        app.router.add_post(
            "/api/relay/probe-connect", self.handle_probe_connect
        )
        app.router.add_post(
            "/api/relay/forward", self.handle_relay_forward
        )
        app.router.add_post(
            "/api/relay/ack", self.handle_relay_ack
        )
        app.router.add_get(
            "/api/relay/voucher", self.handle_relay_voucher
        )
        return app

    async def start(self):
        """Build aiohttp app, bind to port, start serving.

        Over TLS bound to the node key, or not at all: a TLS setup that
        fails raises NoListener before anything starts, and the port — the
        one UPnP maps — has no listener. The caller's log line is the one
        that says so."""
        from desktop.node_identity import get_server_ssl_context
        try:
            ssl_ctx = get_server_ssl_context()
        except Exception as e:
            raise NoListener(f"the peer surface's TLS setup failed, so it opens no listener: {e}") from e
        try:
            def _prep():
                with self._db() as conn:
                    from desktop.p2p import gate_pool, identity_registry
                    identity_registry.ensure_schema(conn)
                    contact_log.ensure_schema(conn)
                    gate_pool.ensure_schema(conn)
            await asyncio.get_event_loop().run_in_executor(None, _prep)
        except Exception as e:
            logger.warning(f"peer schema init failed: {e}")
        self._contact_log.start()
        try:
            await asyncio.get_event_loop().run_in_executor(None, self._price().calibrate_w)
            logger.info("gate price unit w = %.1f ms", self._price().w_ms)
            self._admission()          # eager: the idle gold seeder rides the load meter from now on
        except Exception as e:
            logger.warning(f"gate price calibration failed: {e}")
        self._app = self.build_app()

        self._runner = web.AppRunner(
            self._app,
            access_log=None,
            keepalive_timeout=30,    # close idle keep-alive after 30s
        )
        await self._runner.setup()

        self._site = web.TCPSite(
            self._runner, "0.0.0.0", self.port, ssl_context=ssl_ctx,
            reuse_address=REUSE_ADDRESS,
            shutdown_timeout=5.0,    # fast restart on health-check failure
        )
        try:
            await self._site.start()
            logger.info(f"Sync server listening on HTTPS port {self.port}")
        except OSError as e:
            logger.error(f"Failed to bind port {self.port}: {e}")
            raise

    async def stop(self):
        """Graceful shutdown."""
        if self._site:
            await self._site.stop()
        if self._runner:
            await self._runner.cleanup()
        # A start that fails after this leaves no stopped site behind: the
        # health check then reads "no site" and starts again, where a stale
        # site wedged it (its stop() raised at every later restart).
        self._site = self._runner = self._app = None
        await asyncio.get_event_loop().run_in_executor(None, self._contact_log.stop)
        if self._pool is not None:
            self._pool.closeall()
            self._pool = None
        logger.info("Sync server stopped")
