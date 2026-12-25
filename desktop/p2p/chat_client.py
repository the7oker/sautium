"""The CLIENT half of chat, one implementation for both runtimes.

The launcher's P2PManager composes it, and the Docker backend builds it
beside the sync walk (backend/main.py `_build_chat_client`), as the walk
became one on 2026-09-08. What it does: the friends' addresses (LAN by
identity, the known-good cache, the DHT, the master's Worker hint), the
contacts (the shipped Support contact, the handshakes that resolve a
`pending:` contact, the nudge, the rotation notices), the outbox (direct
push, relay forward with the recipient's receipt, the master's Worker
mailbox), the history pull, the wake streams it holds as a client (relay #0,
the master, and the peer relays an unreachable node recruits), and the
reachability verdict (the master's probe, the runtime's local tells, the
inbound proof). The verdict keeps the port it was made at (since 2026-12-14,
P2P-OFFER-1, B-441): its consumers ask "reachable at the port named"
(`reachable_at`) — the DHT's announces, the relay role, the directory's
listing, this client's relay need — so a mapping lost or moved since counts
for nothing until a verdict at the port named now. A peer relay gets a
voucher only with a place in the voucher book (since 2026-12-20,
RELAY-VOUCHER-1, B-460: `_vouch`, the table relay_vouchers): never more peer
relays hold a live one of ours than a relay's count lets carry us, so no
stranger's relay keys can make an honest relay let us go.

The SERVER half stays on each peer surface (desktop/p2p/sync_server.py,
backend/routers/peer_chat.py); what both halves spell alike is in chat_wire.
Each runtime injects what is its own: the store (a ChatService), the
identity, the DHT, the LAN tier, the port the probe dials back, its local
reachability tells and the verdict's consumers, and the callbacks for what
arrives. The master runs no client half (p2p_chat.start_client says why).

The store blocks: every call goes through one thread of this client's own,
so the loop that runs it — the backend's serves the Web UI — never waits on
a chat query, the store's one connection is never used from two threads,
and the calls keep their order.
"""

import asyncio
import contextlib
import hashlib
import json
import logging
import random
import re
import secrets
import time
import uuid as uuid_mod
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Awaitable, Callable, NamedTuple, Optional
from urllib.parse import quote

import psycopg2

from desktop import tls_trust
from desktop.p2p import chat_wire, diag_protocol, master_node, relay_admit, wire
from desktop.p2p.addrs import canon_host, fmt_addr, is_internet_vantage
from desktop.p2p.chat_wire import (FORWARD_ACK_TIMEOUT, RELAY_HEADER, VOUCHER_TTL,
                                   delivery_payload, voucher_payload)
from desktop.p2p.peer_auth import pinned_pubkey, pinned_ssl_context

logger = logging.getLogger(__name__)

# What a friend, relay or probed node may answer a chat or relay request
# with (wire.read_json): a history export is the largest, the rest are a few
# fields. Each request's session already bounds its time.
PEER_ANSWER_CAP = 8 * wire.MiB
PEER_HEALTH_CAP = 256 * wire.KiB
# A handshake's, a voucher's, a probe's or a forward's answer: a few fields
# (a grant at most) — over channels anyone claiming an invite may answer.
PEER_SMALL_CAP = 64 * wire.KiB
# A relay holds our forward open until the recipient signs a receipt; give
# it that window plus the round trip before we give up on the request.
FORWARD_TIMEOUT = FORWARD_ACK_TIMEOUT + 10
# A contact made by accepting a mailed invite nudges its inviter at a refusal
# of its handshake in at most one resolver pass in this long while the
# answers are busy ones.
NUDGE_RETRY_S = 600
# The database did not answer: no word on the friend, message or frame in
# hand, so it ends the pass — anything else is that one's own.
_DB_AWAY = (psycopg2.OperationalError, psycopg2.InterfaceError)
# A peer relay is a stranger that announced the capability: what its stream
# may send before this node lets it go (and asks it again in an hour), in
# lines (an event is two: its line and the blank one that ends it). A real
# relay sends a keepalive per 15 s and a frame per message forwarded to us —
# a few a minute, a backlog drained after a friend's absence. Refusals bound
# the abuse a relay can do with real frames (it cannot forge a stored one).
RELAY_FRAMES_PER_WINDOW = 600
RELAY_REFUSALS_PER_WINDOW = 5          # deliveries that did not open, or came again
RELAY_WINDOW_S = 60
# A relay's wake stream is dialled again after a failure on a backoff that
# doubles up to RECONNECT_CAP_S. The master's, while a message waits kept for
# Support (L4): nothing reaches a node behind NAT to say the master is back
# but its own retry — the master's drain pings a stream that is not there yet
# at its start — and the person reads "Kept for Support" until it connects.
RECONNECT_CAP_S = 300.0
KEPT_RECONNECT_CAP_S = 60.0


def replied_friends(notes) -> set:
    """The friends a reply was just stored for: the msg:{friend_id}:out
    payloads among `notes` on sautium_chat (trg_p2p_messages_notify) — read
    alike by both runtimes' listeners."""
    out = set()
    for note in notes:
        parts = (note.payload or "").split(":")
        if (note.channel == "sautium_chat" and len(parts) == 3 and parts[0] == "msg"
                and parts[2] == "out" and parts[1].isdigit()):
            out.add(int(parts[1]))
    return out


def upnp_heuristic(upnp):
    """The local CGNAT tell, no network calls: a router whose own WAN address
    is private or RFC 6598 stands behind another NAT. (status, detail) or
    None — the launcher's, and a host-networked Docker node's, which has the
    host's router. A WAN address other than the one the DHT's peers see is
    no tell (public_addresses): a second WAN, a VPN on the router and votes
    anybody can forge look the same as a carrier's NAT, and a reachable node
    taken for one holds its announces and hides behind relays."""
    import ipaddress
    cgnat_net = ipaddress.ip_network("100.64.0.0/10")
    wan = upnp.external_ip if upnp else None
    if wan:
        try:
            addr = ipaddress.ip_address(wan)
            if addr.is_private or addr in cgnat_net:
                return ("cgnat", f"router WAN {wan} is private/carrier-grade")
        except ValueError:
            pass
    return None


def public_addresses(upnp, dht=None) -> frozenset:
    """The internet addresses this node takes for its own router's: a peer at
    one of them stands behind the same router. The one the router names, and
    only where it names none (no UPnP, a router behind another) the one the
    DHT's peers see (`dht`): they are strangers, and their votes can be
    forged — some 60 packets no one asked for move the outcome (measured on a
    closed network, 2026-12-25). So the word of a router stands against
    theirs, and a node choosing whom to ask for its verdict gives none at
    all (`dht` None): a forged master's address would leave the master out."""
    wan = upnp.external_ip if upnp else None
    known = {wan} if wan and is_internet_vantage(wan) else dht.seen_addresses if dht else ()
    return frozenset(canon_host(a) for a in known if is_internet_vantage(a))


# Where a relay's knock reached us, as its refusal says it: an address and a
# port, nothing else into the log or the verdict's detail.
_SEEN_AT = re.compile(r"\[?[0-9A-Fa-f:.]{2,45}\]?:[0-9]{1,5}")

# The verdict's detail (shown on the Network screen's reachability row)
# when the only node that could look stands behind this node's own router
SAME_ROUTER_DETAIL = ("Cannot be checked from here: the only node that could look is behind "
                      "this node's own router.")


# What a cert-gated issuer answers a handshake whose identity lacks its
# certificate or its proof (identity_registry.IdentityGate.admit). An issuer
# before 2026-11-18 answered an absent certificate "invalid".
_LACKING_REFUSALS = {
    "certificate": ("identity certificate required", "identity certificate invalid"),
    "proof": ("identity proof required",),
}
# An issuer too small to check a proof-of-work identity
# (identity_registry.UNVERIFIABLE): the same answer until OUR identity is
# another — a verified email, which every node knows by its signature.
_UNVERIFIABLE_REFUSAL = "identity proof cannot be checked on this node"


@dataclass(frozen=True)
class ClientIdentity:
    """This node's account as the client speaks it. `cert_bundle()` is
    {"cert", "proof"} (the proof None until mined) or None without a
    certificate — loaded lazily, the certificate and the proof can land
    after the client exists. `identity_dir` holds the rotation archive (None:
    node_identity's own folder, the launcher's)."""
    public_key_hex: str
    username: str
    invite_code: str
    sign: Callable[[bytes], bytes]
    cert_bundle: Callable[[], Optional[dict]]
    identity_dir: Optional[Path] = None


class _ProbeResult(NamedTuple):
    """One reachability probe cycle. `verdict` None = no internet vantage
    answered; `retry_soon` = the reason is transient (master mid-resolution,
    cooldown) rather than settled."""
    verdict: Optional[bool]
    detail: str
    retry_soon: bool = False
    asked_lately: bool = False      # on cooldown: no probe was made, the verdict stands


def _said_if_failed(future) -> None:
    """The end of a verdict's turn handed on without being awaited (a port
    moved, an inbound proof), said if it failed — never left to asyncio's
    "exception was never retrieved"."""
    if not future.cancelled() and future.exception() is not None:
        logger.error("the reachability verdict's consumers failed", exc_info=future.exception())


def _iso_utc(ts) -> str:
    """Message timestamp as a tz-aware ISO string (the wire format both
    /api/chat/message and the relay envelope use)."""
    out = ts.isoformat() if hasattr(ts, "isoformat") else str(ts)
    if "+" not in out and not out.endswith("Z"):
        out += "+00:00"
    return out


def accepted_pubkey(result: dict, expected_invite: str, expect_master: bool = False,
                    fingerprint: Optional[str] = None) -> Optional[str]:
    """The responder's public key — or None when it does not belong to
    the contact we set out to reach.

    An invite code is SHA-256(pubkey)[:6]: it cannot produce a key, but
    it can prove one. Only the RECEIVER of a handshake used to check
    that binding, so an initiator accepted whatever key answered — and
    DHT announces are unauthenticated, so anyone willing to announce a
    contact's infohash could hand us their own key and read everything
    addressed to that contact from then on. The mutual-add rule does
    not help: our own key and invite ride in the handshake we just
    sent them.

    Everything downstream — E2E encryption, delivery receipts, the
    relay's whole "cannot lie about delivery" property — is anchored
    to this one comparison.
    """
    from desktop.node_identity import verify_invite_code
    pubkey = result.get("public_key_hex", "")
    if not pubkey:
        return None
    if expect_master:
        if pubkey.lower() != master_node.MASTER_PUBKEY_HEX.lower():
            # The shipped contact is pinned by its full key: 48 bits of
            # fingerprint are grindable, 256 are not.
            logger.warning("Handshake answered for the master with a "
                           "foreign key %s… — ignoring", pubkey[:16])
            return None
        return pubkey
    if not verify_invite_code(expected_invite, pubkey) or not chat_wire.binds(fingerprint, pubkey):
        logger.warning(
            "Handshake for %s answered with key %s… that does not match "
            "the invite code or the key the contact was made with — "
            "ignoring (impersonation attempt or a peer that rotated keys "
            "without notifying us)",
            expected_invite, pubkey[:16])
        return None
    return pubkey


def _verify(pubkey_hex: str, message: bytes, signature: bytes) -> bool:
    from desktop.node_identity import verify_signature
    return verify_signature(message, signature, pubkey_hex)


def nudge_invite(friend: dict, pinned: Optional[str]) -> Optional[str]:
    """The invite a refused handshake's nudge names: a contact made by
    accepting a mailed invite nudges its inviter, armed by the acceptance
    itself (accepted_invite_id) until an answer spends it
    (ChatClient._nudge_refused), and only over a channel the inviter's own
    key holds — the nudge names the invite. None when there is nothing to
    nudge with, or nobody to nudge here."""
    accepted, bound = friend.get("accepted_invite_id"), friend.get("key_fingerprint")
    if accepted and bound and not friend.get("join_token_id") and pinned \
            and chat_wire.binds(bound, pinned):
        return accepted
    return None


def verify_delivery_receipt(ack: dict, expected_pubkey: str,
                            message_uuid: str, ct_hash: str) -> bool:
    """The receipt must be signed by the RECIPIENT over exactly the
    message we sent — that is what makes a relay unable to fake
    delivery."""
    from desktop.node_identity import verify_signature
    if (ack.get("public_key_hex", "").lower() != expected_pubkey.lower()
            or ack.get("message_uuid") != message_uuid
            or ack.get("ciphertext_sha256") != ct_hash):
        return False
    try:
        return verify_signature(
            delivery_payload(message_uuid, ct_hash).encode("utf-8"),
            bytes.fromhex(ack.get("signature", "")), expected_pubkey)
    except (ValueError, TypeError):
        return False


class ChatClient:
    """The client half of chat for one node (module docstring)."""

    PEER_RELAY_K = relay_admit.PEER_RELAY_K   # peer relays held on top of the master
    RELAY_SCAN_INTERVAL = 10 * 60
    # A peer relay's voucher book place (_vouch): its first voucher is a
    # short one — a relay that takes it and refuses us holds the place for
    # this and an hour, and never moves it. Only a renewal does, to a full
    # VOUCHER_TTL: a stream dialled again RENEW_BEFORE_S before its voucher
    # lapses, after it carried us MIN_CARRY_S at least — a relay that lets
    # one dial in for a moment near the end gains nothing.
    FIRST_VOUCHER_S = 2 * 3600
    RENEW_BEFORE_S = 3600
    MIN_CARRY_S = 3600

    def __init__(self, store, *,
                 identity: Callable[[], Optional[ClientIdentity]],
                 announce_port: Callable[[], int],
                 dht=None, lan=None,
                 heuristic: Optional[Callable[[], Optional[tuple]]] = None,
                 own_addresses: Optional[Callable[[], frozenset]] = None,
                 on_reachability: Optional[Callable[[str, str, Optional[int]], Awaitable[None]]] = None,
                 on_incoming: Optional[Callable[[dict], None]] = None,
                 on_warrant: Optional[Callable[[dict, tuple], None]] = None,
                 on_master_reachable: Optional[Callable[[tuple], None]] = None,
                 clock: Callable[[], float] = time.time):
        """
        Args:
            store: a ChatService on this node's database and key.
            identity: () -> ClientIdentity | None (no account yet).
            announce_port: () -> the port the master's probe dials back —
                the one peers dial (a UPnP external port when mapped), and
                the one a verdict counts at (reachable_at).
            dht: a DHTService (desktop/p2p/dht_service.py) or None; may be
                set later (`client.dht = ...`), the DHT starts after.
            lan: a LANDiscovery or None (a container on a bridge).
            heuristic: () -> (status, detail) | None, the local tells.
            own_addresses: () -> the public address this node's router names
                (public_addresses with no DHT), where the runtime has one to
                ask: a vantage there is not asked for the verdict.
            on_reachability: the runtime's consumers of a verdict:
                (status, detail, the port it was made at or None).
            on_incoming: a message stored from a relay, or a history pull
                that imported (`history_sync`).
            on_warrant: a support warrant from the master's stream, with
                the master's address (desktop/p2p/diag_worker.py); None
                drops it.
            on_master_reachable: the master's stream connected, at (ip, port).
            clock: the wall the voucher book reads (_vouch) — a peer
                voucher's end and its place's, and when a stream's voucher
                lapses: one clock for all three.
        """
        self.store = store
        self._identity = identity
        self._announce_port = announce_port
        self.dht = dht
        self.lan = lan
        self._heuristic = heuristic or (lambda: None)
        self._own_addresses = own_addresses or frozenset
        self._on_reachability = on_reachability
        self._on_incoming = on_incoming
        self._on_warrant = on_warrant
        self._on_master_reachable = on_master_reachable
        self._clock = clock
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="chat-store")
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self.running = False
        self._tasks: list = []
        self._notify: Optional[asyncio.Event] = None
        self._resolve_nudge: Optional[asyncio.Event] = None
        # Token handshakes parked on what our own identity lacks (its
        # certificate, its proof), and the identity they were parked under
        self._identity_wait_invites: set = set()
        self._identity_wait_for: Optional[tuple] = None
        self._reachability_said: Optional[tuple] = None    # the verdict last logged at info
        self._dht_refresh_inflight: set = set()
        # The resolver pass a contact last nudged in (its monotonic start),
        # by friend id: a contact nudges at most one pass in NUDGE_RETRY_S
        # while busy answers keep its nudge armed.
        self._nudged_at: dict[int, float] = {}
        # Peer address cache: friend_id -> peers_list. Persists until a
        # connection failure triggers a refresh.
        self._friend_peer_cache: dict[int, list[tuple]] = {}
        # Friends whose history has been pulled this session (skip re-pull)
        self._history_synced_friends: set[int] = set()
        # (friend id, the answering node's address) -> the history cursor the
        # last pull from it ended on: a pull goes on from it (a wake pulls
        # once per reply), so a thread is read whole once a session and then
        # only what is new — per node: two of one account answer from their
        # own rows.
        self._history_after: dict[tuple, str] = {}
        # Friends a stored message is being pushed to at once (_deliver_now),
        # and those a further message arrived for meanwhile.
        self._pushing: set[int] = set()
        self._push_again: set[int] = set()
        self._push_tasks: set = set()
        # Live peer-relay subscriptions: relay_pubkey -> asyncio.Task
        self._peer_relay_subs: dict[str, asyncio.Task] = {}
        self._relay_refused_until: dict[str, float] = {}     # peer relay key -> when to ask again
        # Until when the master's stream goes bare: it refused our voucher
        # (full, or relay_admit's refusal) — the wake channel stays.
        self._master_relay_denied_until = 0.0
        # Set when the verdict changes: the peer-relay manager acts on it
        # at once instead of at its next scan.
        self._relay_need: Optional[asyncio.Event] = None
        self._peer_relay_addrs: dict[str, tuple] = {}
        # A recruiting pass found no place in the voucher book, said once
        # until a pass holds K again.
        self._book_full_said = False
        # This node among the nodes of its account: every relay keeps one
        # wake stream per instance, so a second machine signed into the same
        # account holds its own stream instead of taking this one's
        # (desktop/p2p/wake_registry.py).
        self._wake_instance = secrets.token_hex(8)
        # unknown | reachable | cgnat | unreachable — see _reachability_loop
        self.reachability = "unknown"
        # The port the verdict was made at: the one the master's probe
        # dialled, or the one an inbound request was reached at (None where
        # none was, as for a local tell). A verdict counts only there
        # (reachable_at): a mapping lost or moved since reads as not
        # reachable at the port named now, until a probe there (B-441).
        self.verdict_port: Optional[int] = None
        # The port where the verdict is the probe's "no" (None: it is not): a
        # passive tell there asks the probe again, once until a verdict is
        # said, and never turns it — its Host is its sender's (B-459).
        self._probe_no_at: Optional[int] = None
        self._tell_asked = False
        # Kept messages the master refused on a direct push, said once each.
        self._refusals_said: set = set()
        # The master's addresses that failed its stream lately: address ->
        # until when a stream tries the others first.
        self._master_failed: dict[tuple, float] = {}
        # A peer relay's frames and refusals, kept across its reconnects.
        self._relay_windows: dict[str, tuple] = {}
        self._recheck: Optional[asyncio.Event] = None
        # When the master last answered a probe, on the monotonic clock (_rest)
        self._probe_answered = float("-inf")
        # The master's first handshake with this node's key (_handshake_
        # accepted): what the master's stream waits for. And a message just
        # kept for Support: the stream's next dial comes sooner (L4).
        self._master_accepted = asyncio.Event()
        self._master_redial = asyncio.Event()
        # The delivery path's state per friend, as last said at info (_say_path)
        self._path_said: dict[int, str] = {}
        # One verdict written at a time, in the order they came: the knock's
        # inbound and the refusal that follows it write the same row.
        self._reachability_lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # Lifecycle and the runtime's events
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """On the loop that runs the client: the identity checks a start
        makes, then every loop of the client half."""
        self._loop = asyncio.get_running_loop()
        self._notify = asyncio.Event()
        self._resolve_nudge = asyncio.Event()
        self._recheck = asyncio.Event()
        self._relay_need = asyncio.Event()
        self.running = True
        try:
            await self._reintroduce_after_identity_change()
        except Exception as e:
            logger.error(f"Identity re-introduction check failed: {e}")
        try:
            await self._ensure_master_contact()
        except Exception as e:
            # A shipped-contact hiccup must never take chat down; the
            # master contact is a convenience.
            logger.error(f"Master contact seeding failed: {e}")
        self._tasks = [asyncio.create_task(c) for c in (
            self._pass_loop(), self._resolve_loop(), self._master_wake_loop(),
            self._peer_relay_manager(), self._reachability_loop())]

    async def stop(self) -> None:
        self.running = False
        if self._notify is not None:
            self._notify.set()
        tasks = [*self._tasks, *self._push_tasks, *self._peer_relay_subs.values()]
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.debug(f"chat client task error during stop: {e}")
        self._tasks, self._peer_relay_subs = [], {}
        self._pool.shutdown(wait=False)

    def _soon(self, fn, *args) -> None:
        """Run fn(*args) on the client's loop — from any thread."""
        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(fn, *args)

    def chat_notes(self, notes) -> None:
        """NOTIFY sautium_chat as the runtime's listener heard it (any
        thread): the pass wakes, and a friend a message was just stored for
        is pushed to at once."""
        self._soon(self._on_notes, list(notes))

    def _on_notes(self, notes: list) -> None:
        if not self.running:
            return
        # A message stored, or a friend seen (a presence bump: they reached
        # us, so what we hold for them may go now) — not a state change
        # (state:{fid}), which the pass itself causes.
        if any(note.channel == "sautium_chat" and not (note.payload or "").startswith("state:")
               for note in notes):
            self._notify.set()
        replies = replied_friends(notes)
        if replies:
            self._deliver_now(replies)

    def resolve_soon(self) -> None:
        """The resolver, now (any thread): a LAN peer appeared, an acceptance
        was picked up, our identity proof was mined."""
        if self._resolve_nudge is not None:
            self._soon(self._resolve_nudge.set)

    def recheck_reachability(self) -> None:
        """Probe again, now or within the minute (any thread; _rest): what
        the probe would see changed — the router mapped the peer port, moved
        it or lost it. The verdict's consumers, this client's relay need
        among them, ask again first, at the port named now: a verdict made at
        another port counts there for nothing until the probe's (B-441)."""
        if self._recheck is not None:
            self._soon(self._recheck_now)

    def probe_again(self) -> None:
        """The probe alone (any thread), at a stranger's word: the DHT's
        voters see this node at another address. The port is as it was, so
        the verdict's consumers hear what the probe finds; told at the word,
        the relay need would recruit at the pace its forgers choose, not at
        RELAY_SCAN_INTERVAL's (_relay_refused: the same rule)."""
        if self._recheck is not None:
            self._soon(self._recheck.set)

    def _recheck_now(self) -> None:
        self._recheck.set()
        self._relay_need.set()
        asyncio.ensure_future(self._say_again()).add_done_callback(_said_if_failed)

    async def _say_again(self) -> None:
        """The verdict as it stands, told to the runtime's consumers again."""
        async with self._reachability_lock:
            if self._on_reachability:
                detail = self._reachability_said[1] if self._reachability_said else ""
                await self._on_reachability(self.reachability, detail, self.verdict_port)

    def reachable_at(self, port: int) -> bool:
        """Whether the verdict says this node is reachable at `port` — the
        one question every consumer asks, at the port it names: the DHT's
        own announces, the relay role, the directory's listing and this
        client's relay need."""
        return self.reachability == "reachable" and self.verdict_port == port

    def _needs_relay(self) -> bool:
        """Known not to be reachable at the port peers are told: behind
        carrier NAT, unreachable, or reachable only at another port (a
        mapping lost or moved) until a probe at this one says otherwise.
        Unknown is no need: a node not yet checked names its best guess."""
        if self.reachability == "reachable":
            return not self.reachable_at(self._announce_port())
        return self.reachability in ("cgnat", "unreachable")

    async def _db(self, fn, *args):
        """fn(*args) on the store's own thread."""
        return await asyncio.get_running_loop().run_in_executor(self._pool, partial(fn, *args))

    # ------------------------------------------------------------------
    # Settings (the store's connection for reads, a short-lived one for
    # writes — executor-safe)
    # ------------------------------------------------------------------

    def _read_setting_blocking(self, key: str):
        with self.store.db_conn().cursor() as cur:
            cur.execute("SELECT value FROM user_settings WHERE key = %s", (key,))
            row = cur.fetchone()
            return row[0] if row else None

    async def setting(self, key: str):
        """One user_settings value (JSONB)."""
        return await self._db(self._read_setting_blocking, key)

    def _write_settings_blocking(self, values: dict, notify: Optional[str] = None) -> None:
        conn = psycopg2.connect(self.store.db_dsn)
        try:
            conn.autocommit = True
            with conn.cursor() as cur:
                for key, value in values.items():
                    cur.execute("""
                        INSERT INTO user_settings (key, value, updated_at)
                        VALUES (%s, %s::jsonb, NOW())
                        ON CONFLICT (key) DO UPDATE
                            SET value = EXCLUDED.value, updated_at = NOW()
                    """, (key, json.dumps(value)))
                if notify:
                    cur.execute(f"NOTIFY {notify}")
        finally:
            conn.close()

    async def _write_settings(self, values: dict, notify: Optional[str] = None) -> None:
        """Upsert user_settings keys; `notify`: the channel their readers
        listen on, said once the values are written."""
        await asyncio.get_running_loop().run_in_executor(
            None, self._write_settings_blocking, values, notify)

    async def master_contact(self) -> Optional[dict]:
        """The resolved master contact, or None."""
        return await self._db(self.store.get_friend_by_public_key, master_node.MASTER_PUBKEY_HEX)

    # ------------------------------------------------------------------
    # Addresses
    # ------------------------------------------------------------------

    async def _note_peer_alive(self, friend_id: Optional[int],
                               pubkey: Optional[str], ip: str, port: int) -> None:
        """One event, two facts: this friend answered us AT this address,
        just now.

        The address goes to the head of the candidate list — a DHT hit only
        proves someone announced an address, never that it answers, so the
        proven one must outrank it.

        `last_seen` moves too, because an answered request is presence.
        Without this a passive peer — the master never pushes, by design —
        goes "offline" five minutes after the handshake while its wake
        stream is still connected and its history pulls still succeed.
        """
        if friend_id:
            peer = (ip, port)
            cached = [p for p in self._friend_peer_cache.get(friend_id, [])
                      if p != peer]
            self._friend_peer_cache[friend_id] = [peer] + cached
        if pubkey and not pubkey.startswith("pending:"):
            await self._db(self.store.update_friend_last_seen, pubkey)

    async def find_friend_peers(self, friend: dict, refresh: bool = False,
                                untargeted: bool = True) -> list[tuple]:
        """Candidate addresses for a friend — the SINGLE source every path
        uses (resolve, push, history pull, wake subscribe). Order: LAN by
        identity, then last-known-good cache, then DHT, then every other
        LAN peer as a final tier.

        That last tier matters on a peer's own LAN: the address a node
        announces in the DHT is its router's public IP, which answers only
        with NAT hairpinning and usually doesn't — while the same node sits
        one hop away on the LAN (or on 127.0.0.1 as a localhost-probed
        Docker node).

        Args:
            friend: friend dict with id, invite_code, public_key_hex.
            refresh: if True, skip cache and do fresh DHT lookup.
                     If fresh lookup finds nothing, the old cached
                     address is kept (peer may come back at same addr).
        """
        fid = friend.get("id")
        invite_code = friend.get("invite_code", "")
        pubkey = friend.get("public_key_hex", "")

        peers: list[tuple] = []

        def add(candidates):
            for p in candidates:
                if p and p not in peers:
                    peers.append(p)

        # 1. LAN by identity — instant and always right when it hits.
        if self.lan:
            lan = self.lan.find_peer_by_invite_code(invite_code)
            if not lan and pubkey and not pubkey.startswith("pending:"):
                lan = self.lan.find_peer_by_node_id(pubkey)
            add([lan])

        # 2. Last known good (_note_peer_alive puts the winner first).
        if fid and not refresh:
            add(self._friend_peer_cache.get(fid, []))

        # 3. DHT — an announcement, not a promise of reachability. Awaited
        # only when it is the ONLY hope (no LAN hit, no known-good cache)
        # or the caller asked for fresh data: a get_peers that finds
        # nothing burns its full 30 s timeout and empty results are never
        # cached, so awaiting it with a working candidate already in hand
        # put half a minute in front of EVERY chat message whenever the
        # DHT was unhealthy (measured 2026-08-19: 30–33 s per message on a
        # LAN pair; the master-wake resolve burned the same 30 s per
        # reconnect attempt). With candidates present the lookup still
        # runs — in the background, refreshing the cache for later calls.
        # The untargeted final tier (every live LAN peer, step 4 below)
        # counts as "something to try now": the push path survives wrong
        # nodes (403 → next candidate), so a cold cache on a LAN pair must
        # not wait out a dead DHT either.
        lan_others = list(self.lan.peers) if self.lan else []

        # Last resort, MASTER only: the Worker-served address hint. Mobile
        # carriers throttle UDP hard enough that a newborn's DHT bootstrap
        # can find zero nodes while HTTPS works — without this tier such a
        # node has NO route to the support/dump/relay node at all. Purely a
        # discovery candidate: the handshake still checks the pinned pubkey.
        # The master is known by its invite code as well as its key: a
        # newborn's contact is still `pending:`, and its first handshake is
        # the very call this tier is for. Nor do untargeted LAN peers stand
        # in for it — they are other nodes, not a route to this one.
        # (2026-10-05: a node born while the master was down never resolved
        # it; on that network the DHT answered no user key at all.)
        if not peers:
            if (pubkey == master_node.MASTER_PUBKEY_HEX
                    or invite_code == master_node.MASTER_INVITE_CODE):
                from desktop.p2p import master_hint
                hint = await asyncio.get_running_loop().run_in_executor(None, master_hint.fetch)
                if hint:
                    add([hint])

        if self.dht and self.dht.is_available:
            if refresh or not (peers or lan_others):
                add(await self.dht.lookup_user(invite_code))
            elif fid and fid not in self._dht_refresh_inflight:
                self._dht_refresh_inflight.add(fid)
                asyncio.ensure_future(self._dht_refresh_peers(fid, invite_code))

        if fid and peers:
            self._friend_peer_cache[fid] = list(peers)
        elif fid:
            add(self._friend_peer_cache.get(fid, []))

        # 4. Every other live LAN peer. A handful of addresses, and the
        # reason a same-LAN or localhost-probed node stays reachable when
        # its DHT address is an unhairpinnable public IP. Not for a caller
        # that holds one address at a time (the master's stream).
        if untargeted:
            add(lan_others)

        return peers

    async def _dht_refresh_peers(self, fid: int, invite_code: str) -> None:
        """Background half of find_friend_peers step 3: merge whatever the
        DHT knows into the friend's candidate cache without holding up the
        caller. Append-only — the known-good head keeps its slot."""
        try:
            found = await self.dht.lookup_user(invite_code)
            if found:
                cached = self._friend_peer_cache.get(fid, [])
                self._friend_peer_cache[fid] = cached + [
                    p for p in found if p not in cached]
        except Exception as e:
            logger.debug(f"background DHT refresh for {invite_code} failed: {e}")
        finally:
            self._dht_refresh_inflight.discard(fid)

    # ------------------------------------------------------------------
    # History
    # ------------------------------------------------------------------

    async def _sync_chat_history(self, friend: dict, peers: list[tuple]) -> dict:
        """Request chat history from a friend's peer and import it, a page
        at a time from where the last pull ended (_history_after), each
        after the `next` cursor of the one before while the peer says there
        is `more` — at most chat_wire.HISTORY_PAGES_PER_PULL pages a pull.

        Returns: import stats {imported, skipped, delivered} or {}.
        """
        if not peers:
            return {}
        friend_pubkey = friend.get("public_key_hex", "")
        if not friend_pubkey or friend_pubkey.startswith("pending:"):
            return {}
        ident = self._identity()
        if not ident:
            return {}

        for ip, port in peers:
            url = f"https://{fmt_addr(ip, port)}/api/chat/history"
            stats = {"imported": 0, "skipped": 0, "delivered": 0}
            pages = 0
            cursor = (friend["id"], fmt_addr(ip, port))
            while pages < chat_wire.HISTORY_PAGES_PER_PULL:
                data = await self._history_page(url, friend_pubkey, ident,
                                                self._history_after.get(cursor))
                if data is None:
                    break
                if pages == 0:
                    await self._note_peer_alive(friend.get("id"), friend_pubkey, ip, port)
                pages += 1
                for k, v in (await self._import_history_page(friend, friend_pubkey, data)).items():
                    stats[k] += v
                after = data.get("next")
                if isinstance(after, str) and after:
                    self._history_after[cursor] = after
                if data.get("more") is not True:
                    break
            if not pages:
                continue
            logger.info(
                f"History sync with {friend.get('username', '?')}: "
                f"{stats} in {pages} page(s)"
            )
            if stats["imported"] > 0 and self._on_incoming:
                self._incoming({"friend_id": friend["id"], "content": "",
                                "timestamp": None, "history_sync": True})
            return stats

        return {}

    def _incoming(self, result: dict) -> None:
        try:
            self._on_incoming(result)
        except Exception as e:
            logger.warning(f"incoming-message callback failed: {e}")

    async def _history_page(self, url: str, friend_pubkey: str, ident: ClientIdentity,
                            after: Optional[str]) -> Optional[dict]:
        """One page of a friend's history export, or None when the peer did
        not answer with one. Each request is signed for that friend alone
        and bound to its time (±60 s server-side), so a captured signature
        replays neither elsewhere nor later."""
        import aiohttp
        nonce = str(uuid_mod.uuid4())
        ts = int(time.time())
        payload = {
            "public_key_hex": ident.public_key_hex,
            "nonce": nonce,
            "ts": ts,
            "signature": ident.sign(chat_wire.history_payload(ts, nonce, friend_pubkey)).hex(),
        }
        if after:
            payload["after"] = after
        try:
            async with aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(ssl=pinned_ssl_context(friend_pubkey))
            ) as session:
                async with session.post(
                    url, json=payload, timeout=aiohttp.ClientTimeout(total=30),
                    allow_redirects=False,
                ) as resp:
                    if resp.status != 200:
                        return None
                    return await wire.read_json(resp, PEER_ANSWER_CAP)
        except Exception as e:
            logger.debug(f"History request to {url} failed: {e}")
            return None

    async def _import_history_page(self, friend: dict, friend_pubkey: str, data: dict) -> dict:
        """One page opened and imported on the store's thread: up to
        HISTORY_EXPORT_MAX boxes to open is no work for the loop."""
        return await self._db(self._import_page_blocking, friend, friend_pubkey, data)

    def _import_page_blocking(self, friend: dict, friend_pubkey: str, data: dict) -> dict:
        """Open each message's envelope of one page and import them: a
        message's uuid and time are the box's, never the listing's, and its
        size is a message's, as on the direct path. A line that does not open,
        or holds what the database does not keep, is left out alone and said
        once a page."""
        from desktop.p2p.chat_service import MAX_ENCRYPTED_CHARS, MAX_PLAINTEXT_CHARS
        raw_messages = data.get("messages", [])
        if not isinstance(raw_messages, list) or not raw_messages:
            return {}
        decrypted = []
        refused: list = []
        for msg in raw_messages[:chat_wire.HISTORY_EXPORT_MAX]:
            try:
                if len(msg["encrypted"]) > MAX_ENCRYPTED_CHARS:
                    raise ValueError("ciphertext over a message's size")
                env = self.store.decrypt_envelope(msg["encrypted"], friend_pubkey)
            except Exception as e:
                refused.append(e)
                continue
            if (msg.get("message_uuid") != env["uuid"]
                    or msg.get("direction") not in ("in", "out")
                    or len(env["text"]) > MAX_PLAINTEXT_CHARS):
                refused.append("it disagrees with its envelope or its size")
                continue
            decrypted.append({
                "message_uuid": env["uuid"],
                "direction": msg["direction"],
                "content": env["text"],
                "timestamp": env["ts"],
                "sig": env["sig"],
            })
        if refused:
            logger.warning(f"{len(refused)} message(s) in the history of {friend_pubkey[:16]}... "
                           f"left out: {refused[0]}")
        if not decrypted:
            return {}
        return self.store.import_history(friend["id"], decrypted)

    # ------------------------------------------------------------------
    # Contacts: the resolver, the nudge, the master contact, rotations
    # ------------------------------------------------------------------

    async def _resolve_loop(self):
        """Resolve pending friends by handshake. The 15 s cadence is the
        resolver's existing fallback (moved as it was); `resolve_soon` cuts
        it short on an event — a LAN peer appeared, an acceptance was picked
        up, our identity proof finished mining (the parked cert-gated
        handshake retries the moment it can succeed)."""
        await asyncio.sleep(5)  # initial delay for LAN beacons to arrive
        while self.running:
            try:
                await self._do_resolve_pending()
            except Exception as e:
                logger.warning(f"Resolve pending friends error: {e}")
            try:
                await asyncio.wait_for(self._resolve_nudge.wait(), 15)
            except asyncio.TimeoutError:
                pass
            self._resolve_nudge.clear()

    async def _do_resolve_pending(self):
        """Check LAN/DHT peers for pending friends and do handshake."""
        await self._deliver_rotation_notices()
        pass_at = time.monotonic()
        friends = await self._db(self.store.get_friends)
        if not self._master_accepted.is_set() and any(
                f["public_key_hex"] == master_node.MASTER_PUBKEY_HEX for f in friends):
            # Resolved by no handshake of this client's (a life-data merge of
            # the owner's backup): its stream starts all the same
            self._master_accepted.set()

        # Collect invite codes that are already resolved (have real public key)
        resolved_invites = {
            f["invite_code"] for f in friends
            if not f["public_key_hex"].startswith("pending:")
        }

        pending = []
        for f in friends:
            if not f["public_key_hex"].startswith("pending:"):
                continue
            if f["invite_code"] in resolved_invites:
                # Stale duplicate — real entry already exists, remove this one
                await self._db(self.store.remove_friend, f["id"])
                logger.info(f"Removed stale pending entry for {f['invite_code']}")
                continue
            pending.append(f)

        if not pending:
            return

        ident = self._identity()
        if not ident:
            return

        import aiohttp
        handshake_data = {
            "public_key_hex": ident.public_key_hex,
            "username": ident.username,
            "invite_code": ident.invite_code,
        }

        bundle = ident.cert_bundle()
        own_cert = bundle["cert"] if bundle else None
        own_proof = bundle.get("proof") if bundle else None
        # While our own identity lacks its certificate (not issued yet) or
        # its pow proof (still being mined), a cert-gated issuer can only
        # refuse — friends parked on that refusal are skipped instead of
        # re-asked every tick, until the identity read here changes. The
        # worker's `ready` calls resolve_soon, so the retry happens the
        # moment it can succeed.
        if own_cert is None:
            lacking = "certificate"
        elif own_cert.get("method") == "pow" and own_proof is None:
            lacking = "proof"
        else:
            lacking = None
        held = (own_cert and own_cert.get("sig"), own_proof and own_proof.get("nonce"))
        if held != self._identity_wait_for:
            self._identity_wait_invites.clear()
            self._identity_wait_for = held

        for friend in pending:
            invite = friend.get("invite_code", "")
            if not invite:
                continue

            # Token invites auto-accept: attach the token + a fresh signed
            # timestamp (the issuer skips its mutual-add check on this
            # path, so it demands proof of key possession). Birth cert
            # rides along whenever we have one — the master token requires
            # it as its anti-sybil gate.
            per_friend = dict(handshake_data)
            join_token = friend.get("join_token_id")
            if join_token and invite in self._identity_wait_invites:
                logger.debug(f"Handshake for {invite} waits for our identity "
                             f"{lacking or 'to be one its node can check'}")
                continue
            if join_token:
                ts = int(time.time())
                per_friend["token_id"] = join_token
                per_friend["ts"] = ts
                per_friend["signature"] = ident.sign(
                    f"token_handshake:{ts}:{join_token}:{invite}".encode("utf-8")).hex()
                if own_cert:
                    per_friend["birth_cert"] = own_cert
                    if own_proof:
                        per_friend["identity_proof"] = own_proof
            else:
                # The classic path, signed for this one responder
                # (desktop/p2p/chat_wire.handshake_payload).
                per_friend = chat_wire.sign_handshake(ident.sign, per_friend, invite)

            try:
                peers = await self.find_friend_peers(friend)
            except _DB_AWAY:
                raise
            except Exception as e:
                # What names one contact's node costs the others nothing
                logger.warning(f"Contact {friend['id']} is left for the next pass: {type(e).__name__}")
                continue
            if not peers:
                continue

            nudged = None
            for ip, port in peers:
                url = f"https://{fmt_addr(ip, port)}/api/chat/handshake"
                try:
                    channel_ctx = pinned_ssl_context()
                    async with aiohttp.ClientSession(
                        connector=aiohttp.TCPConnector(ssl=channel_ctx)
                    ) as session:
                        async with session.post(
                            url, json=per_friend, allow_redirects=False,
                            timeout=aiohttp.ClientTimeout(total=10),
                        ) as resp:
                            if resp.status == 200:
                                result = await wire.read_json(resp, PEER_SMALL_CAP)
                                if result.get("accepted"):
                                    peer_pubkey = accepted_pubkey(
                                        result, invite,
                                        expect_master=friend.get("source") == "master",
                                        fingerprint=friend.get("key_fingerprint"))
                                    if (not peer_pubkey
                                            or peer_pubkey.lower() != pinned_pubkey(channel_ctx)):
                                        continue
                                    await self._handshake_accepted(
                                        peer_pubkey, invite, result, ident, ip, port)
                                    break

                            # Handshake rejected — try nudge (auto-reciprocate
                            # via Worker). Peer checks their pending accepts
                            # and adds us if found. Identity-gate answers
                            # (proof pending / verifier busy) are retried by
                            # this loop as they are — a nudge cannot help.
                            if resp.status in (429, 503):
                                logger.debug(
                                    f"Handshake for {invite} deferred by "
                                    f"{ip}:{port}: HTTP {resp.status}")
                                continue
                            if resp.status == 403:
                                err = ""
                                try:
                                    err = (await wire.read_json(resp, PEER_SMALL_CAP)).get("error", "")
                                except Exception:
                                    pass
                                if err.startswith("identity"):
                                    if lacking and err in _LACKING_REFUSALS[lacking]:
                                        # A known-failing precondition on OUR
                                        # side: park this friend until our
                                        # identity changes instead of asking
                                        # again for the same answer.
                                        self._identity_wait_invites.add(invite)
                                        logger.info(
                                            f"Handshake for {invite} parked until our node has its "
                                            "identity (a mined proof, or a verified email)"
                                            if lacking == "proof" else
                                            f"Handshake for {invite} parked until our identity "
                                            "certificate is issued")
                                        break      # same answer from every address
                                    if err == _UNVERIFIABLE_REFUSAL:
                                        # Its node cannot check a mined proof,
                                        # now or later: asked again only when
                                        # our identity is another
                                        self._identity_wait_invites.add(invite)
                                        logger.info(
                                            f"Handshake for {invite} parked: its node is too small "
                                            "to check a proof-of-work identity — a verified email "
                                            "is known to every node")
                                        break
                                    logger.info(
                                        f"Handshake for {invite} refused by "
                                        f"{ip}:{port}: {err}")
                                    continue
                                outcome = await self._nudge_refused(
                                    friend, ip, port, invite,
                                    chat_wire.sign_handshake(ident.sign, handshake_data, invite),
                                    session, pinned_pubkey(channel_ctx), pass_at)
                                nudged = outcome or nudged
                                if outcome == "taken":
                                    break
                except Exception as e:
                    logger.debug(f"Handshake to {ip}:{port} for {invite} failed: {e}")
            if nudged == "answered":
                # Every address of the inviter's key had its nudge this pass,
                # and one answered without taking it (a node of its account
                # without the route): spent.
                await self._db(self.store.nudged, friend["id"])

    async def _handshake_accepted(self, peer_pubkey: str, invite: str, result: dict,
                                  ident: ClientIdentity, ip: str, port: int) -> None:
        """A pending contact resolved: its row bound to the key that answered,
        the issuer's grant kept, presence, and the first history pull."""
        await self._db(self._bind_resolved, peer_pubkey, invite, result.get("username", ""),
                       result, ident.public_key_hex)
        logger.info(f"Pending friend resolved via handshake: {invite} ({ip}:{port})")
        if peer_pubkey.lower() == master_node.MASTER_PUBKEY_HEX.lower():
            self._master_accepted.set()           # the row is resolved: its stream may start
        resolved_friend = await self._db(self.store.get_friend_by_public_key, peer_pubkey)
        await self._note_peer_alive((resolved_friend or {}).get("id"), peer_pubkey, ip, port)
        if peer_pubkey.lower() == master_node.MASTER_PUBKEY_HEX.lower():
            await self._keep_mail_voucher(result.get("mail_voucher"), ident.public_key_hex)
        if resolved_friend:
            await self._sync_chat_history(resolved_friend, [(ip, port)])
            if peer_pubkey.lower() == master_node.MASTER_PUBKEY_HEX.lower():
                # What was written to Support before it answered goes now,
                # where it just answered — the handshake is its event (B-116)
                await self._push_master_outbox(resolved_friend, ip, port)

    async def _keep_mail_voucher(self, voucher, own_pubkey: str) -> None:
        """The master's voucher for its mailbox, from its handshake's answer
        or its stream's header, kept when it is the master's for our key now
        (SUPPORT-FIRST §2.4); anything else is no voucher."""
        if voucher and chat_wire.mail_voucher_holds(voucher, own_pubkey,
                                                    master_node.MASTER_PUBKEY_HEX, _verify):
            await self._db(self.store.keep_mail_voucher, voucher)

    def _bind_resolved(self, peer_pubkey: str, invite: str, username: str,
                       result: dict, own_pubkey: str) -> None:
        self.store.add_friend(public_key_hex=peer_pubkey, invite_code=invite, username=username)
        self._store_incoming_grant(result, own_pubkey)
        if peer_pubkey.lower() == master_node.MASTER_PUBKEY_HEX.lower():
            # What a node with no identity of its own still reaches is part
            # of the identity state its pages hold (routers.p2p.support_known)
            with self.store.db_conn().cursor() as cur:
                cur.execute("NOTIFY sautium_identity")
        # Mirror the recipient-side presence bump: a 200 "accepted" is proof
        # the remote node is alive. Without this update one side of a
        # freshly-paired duo always shows the other as offline because only
        # the accept-handler bumps last_seen.
        self.store.update_friend_last_seen(peer_pubkey)

    async def _nudge_refused(self, friend: dict, ip: str, port: int, invite: str, signed: dict,
                             session, pinned: Optional[str], pass_at: float) -> Optional[str]:
        """After the inviter refused our handshake at one address: the
        contact's nudge (nudge_invite), to every address its key holds in
        one resolver pass, and in at most one pass in NUDGE_RETRY_S. →
        "taken" (a 200: the inviter took it, it is spent, our handshake goes
        again at once), "answered" (an answer that spends it at the pass's
        end — a Docker node of the inviter's account has no nudge route,
        and picks up at its own Friends screen), or None (not nudged, or a
        busy answer — none, 403, 429, 5xx — which keeps it armed)."""
        nudge = nudge_invite(friend, pinned)
        last = self._nudged_at.get(friend["id"])
        if not nudge or (last is not None and last != pass_at and pass_at - last < NUDGE_RETRY_S):
            return None
        self._nudged_at[friend["id"]] = pass_at
        status = await self._try_nudge(ip, port, invite, {**signed, "invite_id": nudge}, session)
        if status == 200:
            await self._db(self.store.nudged, friend["id"])
            self.resolve_soon()
            return "taken"
        if status is None or status in (403, 429) or status >= 500:
            return None
        return "answered"

    async def _try_nudge(self, ip: str, port: int, invite: str, handshake_data: dict,
                         session) -> Optional[int]:
        """POST the nudge → the inviter's status (it answers every nudge it
        takes alike — nothing of the peer's comes back in it), None when it
        did not answer."""
        import aiohttp
        url = f"https://{fmt_addr(ip, port)}/api/chat/invite-accepted"
        try:
            async with session.post(
                url, json=handshake_data, allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                return resp.status
        except Exception as e:
            logger.debug(f"Nudge to {ip}:{port} for {invite} failed: {e}")
        return None

    def _store_incoming_grant(self, result: dict, own_pubkey: str) -> None:
        """Persist the issuer-signed grant from an accepted handshake — the
        contact-recovery document (re-presented when the issuer's device,
        and friends table, changes). On the store's thread."""
        grant = result.get("grant")
        if not grant:
            return
        from desktop.p2p import invite_tokens
        issuer_pubkey = result.get("public_key_hex", "")
        if not invite_tokens.verify_grant(grant, issuer_pubkey):
            logger.warning("Grant from %s failed verification — discarded",
                           result.get("username", "?"))
            return
        if grant.get("guest_pubkey", "").lower() != own_pubkey.lower():
            return
        friend = self.store.get_friend_by_public_key(issuer_pubkey)
        if friend:
            invite_tokens.store_grant(self.store.db_conn(), friend["id"], grant)
            logger.info("Friendship grant stored for %s", result.get("username", "?"))

    async def _reintroduce_after_identity_change(self) -> None:
        """Every friendship this node holds is built on its own key: the peer
        bound our invite code to the key it accepted, and re-checks it on
        every friend-gated request. Which of our keys each friend knows is
        recorded on the row (friends.bound_identity); the node-wide
        p2p.bound_identity is the identity the LAST run held.

        A ROTATION (Profile → nickname / password) left a notice signed by
        the old key in the identity archive: _deliver_rotation_notices hands
        it to each friend as they are reached, and the friendship migrates on
        their side without a new handshake. A REPLACEMENT — a new account
        through the wizard, or a rotation this node no longer holds the
        notice for — has nothing to prove continuity with: every row goes
        back to `pending:` and the resolver introduces us again with the
        invite token. Never the other way round — a re-introduction by token
        after a rotation makes the peer a SECOND friendship (the invite code
        carries a digest of the key), which is what the notice exists to
        avoid.
        """
        from desktop.node_identity import rotation_record
        ident = self._identity()
        if not ident:
            return
        ours = ident.public_key_hex
        bound = await self.setting("p2p.bound_identity")
        if bound == ours:
            return
        if bound is not None:
            if rotation_record(bound, ident.identity_dir) is not None:
                logger.info(
                    "Identity rotated (%s… → %s…): friends get the notice as "
                    "they are reached", bound[:16], ours[:16])
            else:
                reset = await self._db(self.store.unbind_friendships)
                logger.warning(
                    "Identity changed (%s… → %s…): %d friendship(s) queued for "
                    "re-introduction", bound[:16], ours[:16], reset)
        await self._write_settings({"p2p.bound_identity": ours})

    async def _deliver_rotation_notices(self) -> None:
        """Offer each friend not known to bind our current key the notice
        that retires the key they DO know, over the direct path; runs on
        the friend-resolver cadence, so an offline friend gets it when they
        are back rather than a second friendship. A row whose bound key is
        unknown (NULL, from before the column) is offered the chain oldest
        first — a notice for a key the friend never knew is a 404, which
        is an answer: past the last one, they know only the current key.
        A chain is walked one link per pass."""
        from desktop.node_identity import previous_identities
        ident = self._identity()
        if not ident:
            return
        retired = previous_identities(ident.identity_dir)
        if not retired:
            return
        for friend in await self._db(self.store.friends_needing_notice):
            try:
                await self._offer_rotation_notice(friend, retired, ident)
            except _DB_AWAY:
                raise
            except Exception as e:
                # What one friend's node answers costs the others nothing
                logger.warning(f"Rotation notice to friend {friend['id']} is left for the "
                               f"next pass: {type(e).__name__}")

    async def _offer_rotation_notice(self, friend: dict, retired: list,
                                     ident: ClientIdentity) -> None:
        from desktop.node_identity import rotation_record
        ours = self.store.public_key_hex
        bound = friend["bound_identity"]
        if bound is not None:
            record = rotation_record(bound, ident.identity_dir)
            if record is None:
                # A key of ours this node holds no notice for — the
                # token road is all that is left for this friend.
                await self._db(self.store.unbind_friend, friend["id"])
                return
            candidates = [record]
        else:
            candidates = [r for r in (rotation_record(e["public_key_hex"], ident.identity_dir)
                                      for e in retired) if r is not None]
        peers = await self.find_friend_peers(friend)
        if not peers:
            return
        for record in candidates:
            status = await self._post_rotation_notice(friend, peers, record)
            if status == 200:
                await self._db(self.store.set_bound_identity,
                               friend["id"], record["new_public_key"])
                logger.info("Rotation notice accepted by %s (%s… → %s…)",
                            friend.get("username") or friend["public_key_hex"][:16],
                            record["old_public_key"][:16],
                            record["new_public_key"][:16])
                return
            if status != 404:
                return                          # unreachable now — next pass
        # Every notice offered was for a key the friend does not
        # hold. From a walk of the whole chain that means the
        # friendship was made under the current key; from a single
        # recorded link it means the record is stale (the notice
        # landed and the row never heard) — walk the chain next pass.
        await self._db(self.store.set_bound_identity,
                       friend["id"], ours if bound is None else None)

    async def _post_rotation_notice(self, friend: dict, peers: list,
                                    record: dict) -> Optional[int]:
        """The HTTP status the first answering address gave, or None."""
        import aiohttp
        pubkey = friend["public_key_hex"]
        payload = {
            "rotation_message": record["message"],
            "old_signature": record["old_signature"],
            "new_signature": record["new_signature"],
        }
        async with aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(ssl=pinned_ssl_context(pubkey)),
            timeout=aiohttp.ClientTimeout(total=10),
        ) as session:
            for ip, port in peers:
                url = f"https://{fmt_addr(ip, port)}/api/chat/key-rotation"
                try:
                    async with session.post(url, json=payload, allow_redirects=False) as resp:
                        if resp.status == 200:
                            await self._note_peer_alive(friend["id"], pubkey, ip, port)
                        elif resp.status != 404:
                            logger.debug("Rotation notice refused (%d) by %s:%s",
                                         resp.status, ip, port)
                        return resp.status
                except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
                    logger.debug("Rotation notice to %s:%s failed: %s", ip, port, e)
        return None

    async def _ensure_master_contact(self) -> None:
        """Seed the shipped master contact as a pending friend — the
        resolver does the rest (LAN/DHT lookup, token handshake, welcome
        pull). Removal is respected forever via the p2p.master_removed flag;
        a manual re-add clears it (backend)."""
        if not master_node.master_configured():
            return
        ident = self._identity()
        if not ident or master_node.is_master():
            return  # the master must not add itself
        if await self.setting("p2p.master_removed"):
            return
        if await self._db(self._seed_master_contact):
            logger.info("Master contact seeded (%s) — resolver will connect",
                        master_node.MASTER_INVITE_CODE)
            self.resolve_soon()

    def _seed_master_contact(self) -> bool:
        with self.store.db_conn().cursor() as cur:
            # The Support row carries the pin (SEC-S5: the master's key changed
            # with the cost). A resolved row of another key is the master's
            # before a release moved it: it takes the pin, its thread kept,
            # never a second row beside it — the pin's authority is the signed
            # release's. A row still waiting (`pending:` of an older code — or
            # unbound by this node's own new key) waits for the new code: the
            # resolver introduces this node to the master by its token.
            fingerprint = bytes.fromhex(chat_wire.key_fingerprint(master_node.MASTER_PUBKEY_HEX))
            pending = f"pending:{master_node.MASTER_INVITE_CODE}"
            cur.execute("""
                UPDATE friends SET previous_public_key_hex = public_key_hex,
                                   public_key_hex = %s, invite_code = %s,
                                   key_fingerprint = %s
                 WHERE id = (SELECT id FROM friends WHERE source = 'master'
                                AND public_key_hex NOT IN (%s, %s)
                                AND public_key_hex NOT LIKE 'pending:%%' ORDER BY id LIMIT 1)
                   AND NOT EXISTS (SELECT 1 FROM friends WHERE public_key_hex IN (%s, %s))
            """, (master_node.MASTER_PUBKEY_HEX, master_node.MASTER_INVITE_CODE, fingerprint,
                  master_node.MASTER_PUBKEY_HEX, pending, master_node.MASTER_PUBKEY_HEX, pending))
            rekeyed = cur.rowcount
            cur.execute("""
                UPDATE friends SET public_key_hex = %s, invite_code = %s, key_fingerprint = %s,
                                   join_token_id = %s
                 WHERE id = (SELECT id FROM friends WHERE source = 'master'
                                AND public_key_hex LIKE 'pending:%%' AND public_key_hex <> %s
                              ORDER BY id LIMIT 1)
                   AND NOT EXISTS (SELECT 1 FROM friends WHERE public_key_hex IN (%s, %s))
            """, (pending, master_node.MASTER_INVITE_CODE, fingerprint, master_node.MASTER_TOKEN_ID,
                  pending, master_node.MASTER_PUBKEY_HEX, pending))
            if rekeyed or cur.rowcount:
                logger.info("The Support contact takes the master's key of this release (%s)%s",
                            master_node.MASTER_INVITE_CODE,
                            "" if rekeyed else ", introduced again by its token")
            cur.execute(
                "SELECT 1 FROM friends WHERE public_key_hex IN (%s, %s)"
                " OR invite_code = %s",
                (master_node.MASTER_PUBKEY_HEX, f"pending:{master_node.MASTER_INVITE_CODE}",
                 master_node.MASTER_INVITE_CODE))
            if cur.fetchone():
                return False
            cur.execute("""
                INSERT INTO friends (username, public_key_hex, invite_code,
                                     display_name, source, join_token_id, key_fingerprint)
                VALUES (%s, %s, %s, %s, 'master', %s, %s)
                ON CONFLICT (public_key_hex) DO NOTHING
            """, (master_node.MASTER_USERNAME, f"pending:{master_node.MASTER_INVITE_CODE}",
                  master_node.MASTER_INVITE_CODE, master_node.MASTER_USERNAME,
                  master_node.MASTER_TOKEN_ID,
                  bytes.fromhex(chat_wire.key_fingerprint(master_node.MASTER_PUBKEY_HEX))))
            return cur.rowcount == 1

    # ------------------------------------------------------------------
    # Relays: relay #0 (the master), the peer relays, the frames
    # ------------------------------------------------------------------

    async def _master_wake_loop(self) -> None:
        """The master-relay subscription (relay #0): a friend-path wake
        stream with connect-time history catch-up. Peer relays run the same
        machinery with a voucher instead of the friendship. The waits below
        are this loop's existing ones (a contact not resolved yet)."""
        if not master_node.master_configured():
            return
        while self.running:
            try:
                ident = self._identity()
                if (not ident or master_node.is_master()
                        or await self.setting("p2p.master_removed")):
                    await asyncio.sleep(60)
                    continue
                if await self.master_contact():
                    break
            except Exception as e:
                logger.warning(f"master wake loop: {e}")
                await asyncio.sleep(30)
                continue
            # Not resolved yet: the master's first handshake is the event
            await self._master_accepted.wait()
            self._master_accepted.clear()
        if not self.running:
            return

        async def resolve():
            # The best candidate that has not failed the stream lately: an
            # address that answers under another key (a LAN host beaconing
            # the master's public invite) fails the pin and must not hold the
            # stream for good; with every one failed, the least lately.
            # Untargeted LAN peers are no candidates (other nodes, never
            # this one: find_friend_peers' master tier says why).
            master_row = await self.master_contact()
            if not master_row or await self.setting("p2p.master_removed"):
                return None
            peers = await self.find_friend_peers(master_row, untargeted=False)
            if not peers:
                return None
            now = time.time()
            fresh = [p for p in peers if self._master_failed.get(p, 0) <= now]
            return master_row, (fresh[0] if fresh else
                                min(peers, key=lambda p: self._master_failed.get(p, 0)))

        await self._relay_subscription_loop(master_node.MASTER_PUBKEY_HEX, resolve, is_master=True)

    async def _peer_relay_manager(self) -> None:
        """Keep K peer-relay subscriptions alive while this node cannot
        accept inbound connections (Phase D). Hot standby, not failover:
        every held relay announces our invite in parallel, so the death of
        one leaves senders a live candidate instead of a decaying ghost.
        When the node becomes reachable the subscriptions close — being
        findable directly is strictly better than through anyone."""
        await asyncio.sleep(90)   # let DHT bootstrap + reachability settle
        while self.running:
            try:
                await self._relay_pass()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.debug(f"peer relay manager: {e}")
            try:
                await asyncio.wait_for(self._relay_need.wait(), self.RELAY_SCAN_INTERVAL)
            except asyncio.TimeoutError:
                pass
            self._relay_need.clear()

    async def _relay_pass(self) -> None:
        """One look of the manager: the subscriptions that ended dropped;
        every one let go while no relay is needed (_needs_relay); recruited
        while fewer than K are held. At most K at once, whatever moves the
        need: a flapping mapping recruits and lets go, never piles up."""
        for pk, task in list(self._peer_relay_subs.items()):
            if task.done():
                del self._peer_relay_subs[pk]
        ident = self._identity()
        need = self._needs_relay() and ident and self.dht
        if not need:
            for task in self._peer_relay_subs.values():
                task.cancel()
            self._peer_relay_subs.clear()
        elif len(self._peer_relay_subs) < self.PEER_RELAY_K:
            await self._recruit_peer_relays(ident)

    async def _recruit_peer_relays(self, ident: ClientIdentity) -> None:
        """Find relay-capable nodes and subscribe until K are held. A relay
        is recruited only with a place in the voucher book (_vouch), taken
        here; the relays already holding a live voucher of ours cost none and
        are tried first, at the address each was last dialled on — whether
        or not the DHT's sample names them, so a restart finds the relays
        whose places it holds, and our DHT announces stay on stable
        addresses across restarts."""
        import aiohttp
        own = ident.public_key_hex
        book = await self._db(self.store.vouched_relays, own, self._clock())
        known = {pk for pk, _, _ in book}
        candidates = list(await self.dht.lookup_capability("relay") or [])
        if not candidates:
            # Dead DHT: relay volunteers from the Worker directory (Ф16c) —
            # the subscription handshake (voucher, signatures) judges them
            # exactly like DHT-found relays.
            from desktop.p2p import node_hints
            candidates = [(h, p) for h, p, _ in
                          await asyncio.get_running_loop().run_in_executor(
                              None, node_hints.fetch, "relay")]
        # Every client sees the SAME candidate order from the DHT — without
        # a shuffle they all pile onto the first relay in the list and the
        # cap does the load spreading the hard way (429s). Known relays
        # still win afterwards via the sort key.
        random.shuffle(candidates)
        asked = [(host, port) for pk, host, port in book if pk not in self._peer_relay_subs]
        asked += [tuple(c) for c in candidates[:10] if tuple(c) not in asked]
        if not asked:
            return
        scored: list[tuple[int, str, int, str]] = []
        found: set[str] = set()
        async with aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(),
            timeout=aiohttp.ClientTimeout(total=5),
        ) as session:
            for ip, port in asked:
                if len(scored) >= self.PEER_RELAY_K * 3:
                    break
                channel_ctx = pinned_ssl_context()
                try:
                    async with session.get(
                            f"https://{fmt_addr(ip, port)}/health",
                            ssl=channel_ctx, allow_redirects=False) as r:
                        node_id = (await wire.read_json(r, PEER_HEALTH_CAP)).get("node_id", "")
                except Exception:
                    continue
                if not node_id or node_id.lower() != pinned_pubkey(channel_ctx):
                    continue    # /health lies about the channel owner
                node_id = node_id.lower()
                if (node_id == own
                        or node_id == master_node.MASTER_PUBKEY_HEX
                        or node_id in self._peer_relay_subs
                        or node_id in found     # one relay at two addresses: one task
                        or self._relay_refused_until.get(node_id, 0) > time.time()):
                    continue
                found.add(node_id)
                scored.append((0 if node_id in known else 1, ip, port, node_id))
        # Dependency diversity (Ф14): the least similar candidates first —
        # a relay in the /24 of one we already hold is an eclipse waiting to
        # happen — then previously used relays, then the shuffled order.
        from desktop.p2p import similarity
        held = [{"ip": a[0], "pubkey": pk} for pk, a in self._peer_relay_addrs.items()
                if pk in self._peer_relay_subs]
        index = similarity.current()
        ordered = await asyncio.get_running_loop().run_in_executor(
            None, partial(similarity.relay_order,
                          [{"ip": ip, "port": port, "pubkey": node_id, "known": k == 0}
                           for k, ip, port, node_id in scored],
                          held, index.relay_pair if index else (lambda a, b: 0.0)))
        no_place = False
        for cand in ordered:
            if len(self._peer_relay_subs) >= self.PEER_RELAY_K:
                break
            ip, port, node_id = cand["ip"], cand["port"], cand["pubkey"]
            addr = (ip, port)
            if await self._vouch(node_id, "take", addr) is None:
                no_place = True
                continue

            async def resolve(a=addr):
                return (None, a)

            task = asyncio.create_task(self._relay_subscription_loop(
                node_id, resolve, is_master=False))
            self._peer_relay_subs[node_id] = task
            self._peer_relay_addrs[node_id] = addr
            logger.info("Recruited peer relay %s… at %s:%s", node_id[:8], ip, port)
        if no_place and len(self._peer_relay_subs) < self.PEER_RELAY_K:
            if not self._book_full_said:
                logger.info("Peer relays held: %d of %d — the voucher book is full (%d relays "
                            "hold a live voucher of ours, the most a relay's count allows); a "
                            "place frees as one lapses", len(self._peer_relay_subs),
                            self.PEER_RELAY_K, relay_admit.MAX_OTHERS)
            self._book_full_said = True
        elif len(self._peer_relay_subs) >= self.PEER_RELAY_K:
            self._book_full_said = False

    async def _vouch(self, relay_pubkey: str, how: str, at: tuple) -> Optional[int]:
        """The `until` to sign in a voucher for this peer relay, dialled at
        `at` (host, port) — or None:
        no place for it in the voucher book. "take" (the recruiter): a
        relay new to the book takes a free place, FIRST_VOUCHER_S from now;
        "keep" (a dial): the place it holds; "renew" (a stream that carried
        us to its renewal): its place moved to VOUCHER_TTL from now. A relay
        in the book is given the `until` it holds, whatever is asked but a
        renewal. Every peer voucher is signed through here.

        The book (relay_vouchers, B-460) holds the peer relays with a live
        voucher of the key we sign with, at most relay_admit.MAX_OTHERS, the
        master's place apart. A relay keeps proving a voucher it was given
        until it lapses, whether it still carries us or never did, and a
        relay's count lets a key go when more than MAX_OTHERS others prove
        one: so no relay can find us carried past the bound, whatever a
        stranger's relays do with the vouchers they were given."""
        ident = self._identity()
        life = VOUCHER_TTL if how == "renew" else self.FIRST_VOUCHER_S
        now = self._clock()
        return await self._db(self.store.vouch_relay, ident.public_key_hex, relay_pubkey, how,
                              int(now) + life, relay_admit.MAX_OTHERS, at, now)

    async def _relay_subscription_loop(self, relay_pubkey: str, resolve,
                                       is_master: bool) -> None:
        """Hold ONE outbound SSE connection to a relay's wake stream.
        Outbound works from behind any NAT — this is how an unreachable
        node learns 'you have mail' the moment someone writes, instead of
        at its next restart.

        `resolve` is an async callable returning (friend_row_or_None,
        (ip, port)) — the master path resolves through the friends table,
        peer paths through relay discovery. For a peer relay the friend row
        is None: the subscription carries a VOUCHER (query params), there
        is no history to sync with the relay itself, and unknown frames
        degrade to no-ops instead of a history pull. A peer stream is
        renewed RENEW_BEFORE_S before its voucher lapses once it carried us
        MIN_CARRY_S: dialled again at once on the same instance while the
        old stream stays open, so the relay's new stream supersedes it and
        its announce of us stays; one that cannot by then ends as its
        voucher lapses, and so does the task of a relay without a place in
        the voucher book (_vouch)."""
        import aiohttp
        backoff = 5.0
        # The last peer stream carried us to its voucher's renewal: this
        # dial renews it, and that stream stays open until this one is
        # answered — the relay's new stream supersedes it on the same
        # instance, so our slot there and its announce of us never end in
        # between (a relay that noticed the old stream close first would
        # have let our slot go, and a full one would refuse the renewal).
        carried, held_over = False, None
        try:
            while self.running:
                addr, connected, refused = None, False, False
                until, renewed = None, False
                try:
                    ident = self._identity()
                    if not ident:
                        if held_over is not None:
                            await held_over.aclose()
                            held_over = None
                        await asyncio.sleep(60)
                        continue
                    resolved = await resolve()
                    if not resolved:
                        raise ConnectionError("no relay address")
                    relay_row, (ip, port) = resolved
                    addr = (ip, port)
                    own = ident.public_key_hex
                    # A voucher rides along whenever this node needs relaying —
                    # peer relays always (that is their whole point), the master
                    # too while we are unreachable: it then announces us and
                    # COUNTS US AGAINST ITS CAP like any other relay, which is
                    # what makes the load spread instead of pooling on one
                    # laptop. A friend's bare subscription (reachable node, the
                    # phase-A wake channel) carries none and costs no cap slot.
                    # A 429 (relay full) backs off to the bare channel for an
                    # hour rather than losing the wake stream — the peer relays
                    # this node also holds are the ones meant to carry it then.
                    wants_relay = not is_master or self._needs_relay()
                    if wants_relay and (not is_master or time.time() >= self._master_relay_denied_until):
                        if is_master:
                            until = int(time.time()) + VOUCHER_TTL
                        else:
                            until = await self._vouch(relay_pubkey, "renew" if carried else "keep", addr)
                            if until is None:
                                logger.info("Peer relay %s… let go: no place for it in the voucher "
                                            "book", relay_pubkey[:8])
                                return
                    # Signed after the book's answer: a store that kept us waiting
                    # never has the relay read a stale timestamp.
                    ts = int(time.time())
                    sig = ident.sign(
                        f"wake_subscribe:{ts}:{relay_pubkey}:{own}".encode("utf-8")).hex()
                    url = (f"https://{fmt_addr(ip, port)}/api/relay/wake-stream"
                           f"?pubkey={own}&ts={ts}&sig={sig}"
                           f"&instance={self._wake_instance}")
                    headers = {}
                    if until is not None:
                        v_sig = ident.sign(voucher_payload(own, relay_pubkey, until).encode("utf-8")).hex()
                        # The port peers dial us on: the relay knocks there, and a
                        # node that answers needs no relay (relay_admit).
                        url += (f"&invite={quote(ident.invite_code)}"
                                f"&voucher_until={until}&voucher_sig={v_sig}"
                                f"&port={self._announce_port()}")
                    if wants_relay or is_master:
                        # A relay that is not our friend relays for a verified
                        # identity only, and the master vouchers for its mailbox
                        # an identity its gate verified (a key new to it since a
                        # rotation is checked once): our certificate and proof
                        # ride along.
                        bundle = ident.cert_bundle()
                        if bundle:
                            from desktop.p2p.peer_auth import HDR_CERT, encode_cert_bundle
                            headers[HDR_CERT] = encode_cert_bundle(bundle["cert"], bundle.get("proof"))
                    async with contextlib.AsyncExitStack() as stream:
                        # sock_read=45 → two missed 15s keepalives = dead stream
                        session = await stream.enter_async_context(aiohttp.ClientSession(
                            connector=aiohttp.TCPConnector(ssl=pinned_ssl_context(relay_pubkey)),
                            timeout=aiohttp.ClientTimeout(total=None, connect=10, sock_read=45)))
                        resp = await stream.enter_async_context(session.get(
                            url, headers=headers, allow_redirects=False))
                        if held_over is not None:
                            await held_over.aclose()
                            held_over = None
                        if resp.status == 409 and "voucher_sig" in url:
                            body = await self._refused_body(resp)
                            if body is not None:
                                await self._relay_refused(relay_pubkey, body, is_master)
                                if not is_master:
                                    return
                                refused = True
                                raise ConnectionError("the master will not relay for us — "
                                                      "falling back to the bare wake channel")
                        if resp.status in (403, 429) and is_master and "voucher_sig" in url:
                            # Full, or this voucher not taken (a slot still
                            # held under our old invite, a gate's word): the
                            # wake channel goes on bare for the hour.
                            refused = True
                            self._master_relay_denied_until = time.time() + 3600
                            raise ConnectionError(
                                f"the master took no voucher (HTTP {resp.status}) — "
                                "falling back to the bare wake channel")
                        if not is_master and (resp.status in (403, 429)
                                              or resp.headers.get(RELAY_HEADER) == "off"):
                            # A peer relay that is full or will not relay
                            # for us — a friend's that is not relaying
                            # answers with its chat stream, said so: let it
                            # go — the manager recruits another — instead of
                            # holding a slot on it.
                            self._relay_refused_until[relay_pubkey] = time.time() + 3600
                            logger.info("Peer relay %s… refused us (HTTP %s) — released",
                                        relay_pubkey[:8], resp.status)
                            return
                        if resp.status != 200:
                            raise ConnectionError(f"wake subscribe: HTTP {resp.status}")
                        connected = True
                        if is_master:
                            await self._keep_mail_voucher(
                                chat_wire.decode_mail_voucher(
                                    resp.headers.get(chat_wire.MAIL_VOUCHER_HEADER) or ""), own)
                        logger.info("Relay wake stream connected (%s:%s)%s", ip, port,
                                    "" if is_master else " [peer relay]")
                        if relay_row:
                            await self._note_peer_alive(relay_row.get("id"),
                                                        relay_row.get("public_key_hex"), ip, port)
                        backoff = 5.0
                        if is_master and relay_row:
                            await self._master_stream_connected(relay_row, ip, port)
                        last_bump = time.time()
                        # A peer relay's budget outlives its connections: a
                        # relay that reconnects keeps what it spent.
                        frames, refusals = self._relay_windows.setdefault(
                            relay_pubkey, (deque(), deque()))
                        # A voucher that lapses under a live stream proves
                        # nothing to the senders (relay_admit.voucher_holder),
                        # though the relay still carries us: renewed before,
                        # or the stream ends with it.
                        cut_at = lapse_at = None
                        if not is_master:
                            now = asyncio.get_running_loop().time()
                            lapse_at = now + until - self._clock()
                            cut_at = min(lapse_at, max(lapse_at - self.RENEW_BEFORE_S,
                                                       now + self.MIN_CARRY_S))
                        lines = aiter(resp.content)
                        while True:
                            # The cut ends a wait for the next line, never a
                            # frame being handled.
                            cut = asyncio.timeout_at(cut_at)
                            try:
                                async with cut:
                                    raw = await anext(lines)
                            except StopAsyncIteration:
                                break
                            except TimeoutError:
                                if not cut.expired():
                                    raise           # the stream's own read timeout
                                if cut_at == lapse_at:
                                    logger.info("Peer relay %s… let go: its voucher lapsed before "
                                                "the stream carried us long enough to renew it",
                                                relay_pubkey[:8])
                                    return
                                renewed, held_over = True, stream.pop_all()
                                break
                            if not self.running:
                                break
                            # Lines already buffered come back without a
                            # suspension: the loop serves others between them.
                            await asyncio.sleep(0)
                            line = raw.decode("utf-8", "replace").strip()
                            outcome = None
                            if line.startswith("data:"):
                                try:
                                    outcome = await self._handle_relay_frame(
                                        line[5:], relay_row, relay_pubkey, ip, port)
                                except _DB_AWAY:
                                    raise       # no word on the frame: dialled again, it comes again
                                except Exception as e:
                                    logger.warning("A frame from relay %s… is left out: %s",
                                                   relay_pubkey[:8], type(e).__name__)
                                    outcome = "rejected"
                            if outcome == "refused":
                                # The relay's last frame: it ends the stream.
                                if not is_master:
                                    return
                                break
                            # Every line counts, keepalives and blank ones too.
                            if not is_master and self._over_budget(frames, refusals, outcome):
                                self._relay_refused_until[relay_pubkey] = time.time() + 3600
                                self._relay_windows.pop(relay_pubkey, None)
                                logger.warning("Peer relay %s… sent more than a relay does — "
                                               "released", relay_pubkey[:8])
                                return
                            elif relay_row and time.time() - last_bump >= 120:
                                # Keepalives prove the relay is alive.
                                # Throttled to the cadence the relay uses
                                # for us — an UPDATE per 15s keepalive
                                # would NOTIFY the UI into a refetch loop.
                                last_bump = time.time()
                                await self._db(self.store.update_friend_last_seen,
                                               relay_row["public_key_hex"])
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.debug("Relay wake stream (%s…): %s", relay_pubkey[:8], e)
                    if is_master and addr is not None and not connected and not refused:
                        # Only a connect that failed (a pin, no answer) sends
                        # this address behind the others; a stream that ran and
                        # dropped does not, nor a voucher the master answered
                        # (full, or refused): the address works, bare.
                        self._master_failed[addr] = time.time() + 600
                if held_over is not None and not renewed:
                    await held_over.aclose()        # its renewal dial never got an answer
                    held_over = None
                if not self.running:
                    break
                carried = renewed
                if renewed:
                    logger.debug("Peer relay %s…: its voucher renewed", relay_pubkey[:8])
                    continue
                try:
                    cap = await self._reconnect_cap(is_master)
                except psycopg2.Error as e:
                    # The database is away (a restart): the stream retries at
                    # the ordinary cap rather than end with it
                    logger.warning("Relay wake stream (%s…): the kept mail unread: %s", relay_pubkey[:8], e)
                    cap = RECONNECT_CAP_S
                backoff = min(backoff, cap)
                if is_master:
                    await self._rest_master(backoff + random.uniform(0, backoff / 4))
                else:
                    await asyncio.sleep(backoff + random.uniform(0, backoff / 4))
                backoff = min(backoff * 2, cap)
        finally:
            if held_over is not None:
                await held_over.aclose()

    async def _reconnect_cap(self, is_master: bool) -> float:
        """The longest wait before a relay's stream is dialled again: shorter
        for the master's while a message waits kept for Support (L4)."""
        if is_master and await self._db(self.store.kept_for, master_node.MASTER_PUBKEY_HEX):
            return KEPT_RECONNECT_CAP_S
        return RECONNECT_CAP_S

    async def _rest_master(self, seconds: float) -> None:
        """The master stream's wait between dials — shortened to the kept
        cap the moment a message is kept for Support, not at the next dial."""
        deadline = time.monotonic() + seconds
        try:
            await asyncio.wait_for(self._master_redial.wait(), seconds)
        except asyncio.TimeoutError:
            return
        self._master_redial.clear()
        await asyncio.sleep(max(0.0, min(deadline - time.monotonic(), KEPT_RECONNECT_CAP_S)))

    async def _master_stream_connected(self, master: dict, ip: str, port: int) -> None:
        """The master is reachable again, at (ip, port) — the event for what
        is still on its way to it. The connect-time catch-up pull covers the
        wakes missed offline and marks delivered what its drain stored (the
        import marks our rows the master holds); then what is left of its
        outbox, the messages kept in its mailbox included, is pushed to it
        directly — a row the drain missed is delivered now, the master
        dedups by uuid. The runtime hears of it (the launcher's support
        diagnostics resume)."""
        self._master_failed.pop((ip, port), None)
        try:
            await self._sync_chat_history(master, [(ip, port)])
        except _DB_AWAY:
            raise
        except Exception as e:
            logger.warning(f"The master's history is not read this time, the outbox goes on: "
                           f"{type(e).__name__}")
        await self._push_master_outbox(master, ip, port)
        if self._on_master_reachable:
            self._on_master_reachable((ip, port))

    @staticmethod
    def _over_budget(frames: deque, refusals: deque, outcome: Optional[str]) -> bool:
        """One more frame on a peer relay's stream — past what a relay
        sends (RELAY_FRAMES_PER_WINDOW), or past RELAY_REFUSALS_PER_WINDOW
        deliveries that did not open or came again, in RELAY_WINDOW_S."""
        now = time.monotonic()
        for window in (frames, refusals):
            while window and now - window[0] > RELAY_WINDOW_S:
                window.popleft()
        frames.append(now)
        if outcome in ("rejected", "duplicate"):
            refusals.append(now)
        return len(frames) > RELAY_FRAMES_PER_WINDOW or len(refusals) > RELAY_REFUSALS_PER_WINDOW

    async def _push_master_outbox(self, master: dict, ip: str, port: int) -> None:
        """What is still on its way to the master, the messages kept in its
        mailbox included, pushed directly to it at (ip, port) — it is up.
        Beside an immediate push to it a message may go twice (and, both
        failing, be deposited twice): the Worker and the master dedup by
        uuid."""
        leftover = await self._pending_for(master["id"], with_kept=True)
        if leftover:
            await self._push_pending_messages(master["id"], master["public_key_hex"],
                                              leftover, [(ip, port)])

    async def _handle_relay_frame(self, data: str, relay: Optional[dict],
                                  relay_pubkey: str, ip: str, port: int) -> Optional[str]:
        """One SSE frame from a relay.

        `deliver` carries a forwarded message and is answered with a signed
        receipt. Anything else — including a frame kind this build has never
        heard of — falls back to the history pull when the relay is a FRIEND
        (the master): the two are separately deployed binaries, so an
        unknown frame must degrade, not break. A peer relay is not a friend
        and holds no history — there the degradation is a no-op. → the
        delivery's outcome (stored | duplicate | rejected), "refused" for a
        relay's refusal (its last frame), None for any other frame."""
        try:
            frame = json.loads(data)
        except ValueError:
            frame = {}
        if not isinstance(frame, dict):
            frame = {}
        if frame.get("type") == diag_protocol.FRAME_TYPE:
            # A support warrant rides ONLY the master's own stream; a peer
            # relay carrying one is ignored. Handed over, not handled
            # inline — collecting a bundle must not stall the stream that
            # delivers chat (desktop/p2p/diag_worker.py, both runtimes since
            # 2026-11-21). A client built without a handler drops it.
            if relay_pubkey == master_node.MASTER_PUBKEY_HEX:
                if self._on_warrant:
                    self._on_warrant(frame.get("warrant") or {}, (ip, port))
                else:
                    logger.info("Support warrant on the master's stream dropped: "
                                "this node answers no warrant")
            return
        if frame.get("type") == relay_admit.FRAME_TYPE:
            await self._relay_refused(relay_pubkey, frame,
                                      relay_pubkey == master_node.MASTER_PUBKEY_HEX)
            return "refused"
        if frame.get("type") != "deliver":
            if relay:
                await self._sync_chat_history(relay, [(ip, port)])
                if relay_pubkey == master_node.MASTER_PUBKEY_HEX:
                    # The drain's ping (B-92): the pull shows what it stored —
                    # unless our cursor had passed its time; then the kept
                    # message goes to the master directly, deduped by uuid.
                    await self._push_master_outbox(relay, ip, port)
            return None

        envelope = frame.get("envelope")
        if not isinstance(envelope, dict):
            return "rejected"
        result = await self._db(
            partial(self.store.handle_incoming,
                    envelope.get("from_public_key", ""),
                    envelope.get("encrypted", ""),
                    envelope.get("timestamp", ""),
                    message_uuid=envelope.get("message_uuid") or None))
        if result is None:
            # Unknown sender, blocked, oversized or undecryptable — no
            # receipt, so the sender keeps it queued and nobody is misled.
            logger.warning("Relayed message from %s… rejected",
                           str(envelope.get("from_public_key", ""))[:8])
            return "rejected"

        # A duplicate is receipted too — the first receipt may be what was
        # lost; a relay replaying one is bounded by its budget (_over_budget).
        await self._send_delivery_receipt(envelope, relay_pubkey, ip, port)
        if result.get("duplicate"):
            return "duplicate"   # already had it; the receipt above is what was missing
        if self._on_incoming:
            self._incoming(result)
        return "stored"

    @staticmethod
    async def _refused_body(resp) -> Optional[dict]:
        """A 409's body when it is a relay's refusal (relay_admit.refusal) —
        None for anything else, which stays a failed dial as before."""
        try:
            body = await wire.read_json(resp, PEER_SMALL_CAP)
        except Exception:
            return None
        return body if body.get("reason") in (relay_admit.REACHABLE, relay_admit.TOO_MANY) else None

    async def _relay_refused(self, relay_pubkey: str, body: dict, is_master: bool) -> None:
        """A relay will not carry this node (relay_admit): its stream's last
        frame, or a dial's 409, alike. The relay is asked again after its
        `retry_after` — a peer relay is let go meanwhile, the master's stream
        stays as the bare wake channel.

        "reachable": its knock reached our peer surface. The knock's own
        request is what proves it — an internet vantage reached us, and the
        surface's passive tell already turned the verdict, or asked the
        probe where its last word at that port was "no" — so the relay's
        word adds only where it reached us; a verdict not turned by then (a
        node that cannot see its inbound sources, a relay that says what did
        not happen, the probe's "no") is probed again now, never taken from
        the word. The probe alone: the relay manager is not woken by a relay's word — a
        stranger's refusals, as many as it has keys, would recruit again at
        their pace instead of RELAY_SCAN_INTERVAL's."""
        try:
            retry = int(body.get("retry_after"))
        except (TypeError, ValueError, OverflowError):
            retry = relay_admit.REFUSAL_TTL
        retry = min(max(retry, 60), 24 * 3600)
        if is_master:
            self._master_relay_denied_until = time.time() + retry
        else:
            self._relay_refused_until[relay_pubkey] = time.time() + retry
        if body.get("reason") == relay_admit.REACHABLE:
            seen_at = body.get("seen_at")
            if not isinstance(seen_at, str) or not _SEEN_AT.fullmatch(seen_at):
                seen_at = "an address it did not say"
            if is_master:
                logger.info("The master will not relay for us: it reached us at %s — "
                            "the wake channel stays", seen_at)
            else:
                logger.info("Peer relay %s… let us go: it reached us at %s — no relay needed",
                            relay_pubkey[:8], seen_at)
            if self.reachable_at(self._announce_port()):
                await self._apply_reachability("reachable", f"A relay reached this node at {seen_at}.",
                                               self.verdict_port)
            elif self._recheck is not None:
                self._recheck.set()
            return
        try:
            relays = int(body.get("relays"))
        except (TypeError, ValueError, OverflowError):
            relays = 0
        if is_master:
            logger.info("The master will not relay for us: %d other relays already carry us — "
                        "the wake channel stays", relays)
        else:
            logger.info("Peer relay %s… let us go: %d other relays already carry us",
                        relay_pubkey[:8], relays)

    async def _send_delivery_receipt(self, envelope: dict, relay_pubkey: str,
                                     ip: str, port: int) -> None:
        """Sign the receipt the sender verifies. Signing only AFTER
        handle_incoming succeeded is what makes a fabricated envelope
        unprovable: it never decrypts, so it never gets signed."""
        import aiohttp
        ident = self._identity()
        if not ident:
            return
        message_uuid = envelope.get("message_uuid", "")
        ct_hash = hashlib.sha256(envelope.get("encrypted", "").encode("utf-8")).hexdigest()
        payload = {
            "public_key_hex": ident.public_key_hex,
            "message_uuid": message_uuid,
            "ciphertext_sha256": ct_hash,
            "signature": ident.sign(delivery_payload(message_uuid, ct_hash).encode("utf-8")).hex(),
        }
        try:
            async with aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(ssl=pinned_ssl_context(relay_pubkey)),
                timeout=aiohttp.ClientTimeout(total=10),
            ) as session:
                async with session.post(f"https://{fmt_addr(ip, port)}/api/relay/ack",
                                        json=payload, allow_redirects=False) as resp:
                    if resp.status != 200:
                        logger.debug("Receipt refused by relay: %s", resp.status)
        except Exception as e:
            # The message IS stored; only the sender's confirmation is lost,
            # and their retry will produce a fresh forward we dedup on.
            logger.debug(f"Delivery receipt to {ip}:{port} failed: {e}")

    # ------------------------------------------------------------------
    # Reachability
    # ------------------------------------------------------------------

    async def note_unreachable(self, detail: str) -> None:
        """A local fact that nobody can reach this node: its runtime's peer
        surface has no listener. Said at once, on the running client's loop
        — a probe within the master's cooldown would keep the verdict it
        replaces — and the runtime's local tells (`heuristic`) say it at
        every probe after."""
        await self._apply_reachability("unreachable", detail, None)

    def note_inbound_reachable(self, port: Optional[int]) -> None:
        """Passive proof from the peer surface (on the client's loop): a
        non-LAN peer just reached us at `port`, the one its request names
        (addrs.host_port; None where it names none) — definitive
        'reachable' there, overrides every heuristic. It counts only at the
        port this node names now: one reached elsewhere, or at a port it did
        not say, proves nothing about where peers dial, and a request's
        Host is its sender's to write — so it never takes a verdict away,
        and never overturns the probe's "no" at that port (B-459): a
        stranger who reaches the node at another port can name this one.
        There it asks the probe again instead, once until a verdict is
        said; the last probe that could see the port is the judge (a
        relay's knock settles through it too), and one that found no
        vantage since leaves its "no" standing. Where no probe has said
        "no" at the port, the tell is the only evidence there is, and
        counts."""
        if not self.running or port is None or port != self._announce_port():
            return
        if self.reachable_at(port):
            return
        if self._probe_no_at == port:
            if not self._tell_asked and self._recheck is not None:
                self._tell_asked = True
                self._recheck.set()
            return
        self.reachability, self.verdict_port = "reachable", port
        if self._relay_need is not None:
            self._relay_need.set()
        asyncio.ensure_future(self._tell_says(port)).add_done_callback(_said_if_failed)

    async def _tell_says(self, port: int) -> None:
        """The passive tell's verdict, said under the lock — unless the
        probe said "no" at that port while it waited there: the probe's word
        stands, as it was said."""
        async with self._reachability_lock:
            if self._probe_no_at == port:
                status, _, said_at = self._reachability_said
                self.reachability, self.verdict_port = status, said_at
                return
            await self._say_reachability("reachable", "inbound request observed", port)

    async def _apply_reachability(self, status: str, detail: str, port: Optional[int],
                                  refuted: Optional[bool] = False) -> None:
        """`refuted`: the verdict is the probe's "no" at `port` (True), or
        no probe's word at all (None: a "no" it said at `port` before
        stands — the last probe that could see decides there)."""
        async with self._reachability_lock:
            await self._say_reachability(status, detail, port, refuted)

    async def _say_reachability(self, status: str, detail: str, port: Optional[int],
                                refuted: Optional[bool] = False) -> None:
        if (status, port) != (self.reachability, self.verdict_port) and self._relay_need is not None:
            self._relay_need.set()
        self.reachability, self.verdict_port = status, port
        if refuted is None:
            refuted = port is not None and self._probe_no_at == port
        self._probe_no_at, self._tell_asked = (port if refuted else None), False
        if self._on_reachability:
            await self._on_reachability(status, detail, port)
        # A verdict is news once: the same one again (a node that waits for
        # its identity re-checks every minute) is per-pass noise — in the log,
        # and to the pages: the Sync screen's Reachable row is told of a
        # verdict that changed (the node's network state rides
        # sautium_identity), where until 2026-11-24 it saw one at whatever
        # woke the page next
        said = (status, detail, port)
        await self._write_settings({
            "p2p.reachability": status,
            "p2p.reachability_detail": detail,
            "p2p.reachability_checked_at": datetime.now(timezone.utc).isoformat(),
        }, notify=None if said == self._reachability_said else "sautium_identity")
        at = f" at port {port}" if port is not None else ""
        logger.log(logging.DEBUG if said == self._reachability_said else logging.INFO,
                   f"Reachability: {status}{at} ({detail})")
        self._reachability_said = said

    async def _probe_reachability_via_master(self, port: int) -> _ProbeResult:
        """Definitive test — ask the master to connect back to our peer
        port, `port` (BT-tracker style): its verdict is the verdict at that
        port. Only the master's globally routable
        addresses are asked: a call-back from a LAN or loopback vantage
        tests the wrong network — a Docker master on this very host dialled
        its own container loopback and answered `false` (2026-09-08) — so
        the master refuses such a verdict (`reachable: null`) and we never
        spend its per-key cooldown on one. The Worker's address hint stands
        in when the organic tiers know the master by LAN alone. A vantage at
        this node's own public address is behind the same router and is no
        vantage either: its call-back would land on the router's forward of
        that port, its own or anyone's, and `false` from it wrongly silenced
        a node whose mapping worked (PI-NODE-2B §8.3) — it is not asked, and
        one that finds as much itself says so (`same_router`)."""
        if not master_node.master_configured():
            return _ProbeResult(None, "no master configured")
        ident = self._identity()
        if not ident:
            return _ProbeResult(None, "no account yet", retry_soon=True)
        master = await self.master_contact()
        if not master:
            return _ProbeResult(None, "master contact not resolved yet", retry_soon=True)
        peers = await self.find_friend_peers(master)
        own = self._own_addresses()
        internet = [p for p in peers if is_internet_vantage(p[0])]
        if not internet:
            from desktop.p2p import master_hint
            hint = await asyncio.get_running_loop().run_in_executor(None, master_hint.fetch)
            if hint and is_internet_vantage(hint[0]):
                internet = [hint]
        vantages = [p for p in internet if canon_host(p[0]) not in own]
        if not vantages:
            if internet:
                return _ProbeResult(None, SAME_ROUTER_DETAIL)
            if not peers:
                return _ProbeResult(None, "master not resolved yet", retry_soon=True)
            known = ", ".join(fmt_addr(ip, p) for ip, p in peers)
            return _ProbeResult(None, f"no internet vantage: master known only at {known}",
                                retry_soon=True)
        ts = int(time.time())
        sig = ident.sign(
            f"probe_request:{ts}:{master_node.MASTER_PUBKEY_HEX}:{port}".encode("utf-8")).hex()
        payload = {"public_key_hex": ident.public_key_hex, "port": port, "ts": ts, "signature": sig}
        import aiohttp
        same_router = False
        for ip, mport in vantages:
            try:
                async with aiohttp.ClientSession(
                    connector=aiohttp.TCPConnector(
                        ssl=pinned_ssl_context(master_node.MASTER_PUBKEY_HEX)),
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as session:
                    async with session.post(
                            f"https://{fmt_addr(ip, mport)}/api/relay/probe-connect",
                            json=payload, allow_redirects=False) as resp:
                        self._probe_answered = time.monotonic()
                        if resp.status == 429:
                            return _ProbeResult(None, "master probe on cooldown", retry_soon=True,
                                                asked_lately=True)
                        if resp.status != 200:
                            continue
                        data = await wire.read_json(resp, PEER_SMALL_CAP)
                        await self._note_peer_alive(master.get("id"),
                                                    master_node.MASTER_PUBKEY_HEX, ip, mport)
                        seen = fmt_addr(data.get("observed_ip") or "unknown", port)
                        verdict = data.get("reachable")
                        if verdict is None:
                            # The master still saw a LAN/loopback source —
                            # a hairpin that keeps the private address — or
                            # found itself behind our router.
                            same_router |= data.get("same_router") is True
                            logger.debug(f"Probe via {fmt_addr(ip, mport)}: "
                                         f"no vantage (seen as {seen})")
                            continue
                        if verdict:
                            return _ProbeResult(True, f"master probe connected (seen as {seen})")
                        return _ProbeResult(
                            False, "master probe failed: "
                            f"{data.get('error') or 'no answer'} (seen as {seen})")
            except Exception as e:
                logger.debug(f"Probe via {fmt_addr(ip, mport)} failed: {e}")
        return _ProbeResult(None, SAME_ROUTER_DETAIL if same_router
                            else "master probe: no vantage answered")

    async def _reachability_loop(self) -> None:
        """Adaptive-cadence self-check (existing cadence, moved): retry every
        RETRY_UNKNOWN while the probe has nothing to ask yet — at startup the
        master contact is usually mid-resolution — then settle into the
        infrastructure cadence (6 h, like REANNOUNCE); a probe that WAS asked
        and returned no verdict is settled too. Passive inbound proof
        overrides in between via note_inbound_reachable — except the probe's
        "no" at the same port, which it asks to look again. Each verdict is the
        verdict at the port the cycle read (the probe dials it): an inbound
        proof stands where no probe answered only while it was made at that
        same port — a port that moved since is unknown, as any port not yet
        checked."""
        RETRY_UNKNOWN = 60
        await self._rest(20)  # let UPnP/DHT settle after startup
        while self.running:
            retry_soon = True
            try:
                port = self._announce_port()
                probe = await self._probe_reachability_via_master(port)
                if probe.asked_lately and self.reachability != "unknown":
                    # Asked again within the master's cooldown (a relay's
                    # refusal asked for a look): what the last probe found
                    # stands — "unknown" would let every peer relay go.
                    await self._rest(RETRY_UNKNOWN)
                    continue
                heuristic = self._heuristic()
                status, detail = "unknown", probe.detail
                if probe.verdict is True:
                    status = "reachable"
                elif probe.verdict is False:
                    status, detail = heuristic or ("unreachable", detail)
                elif heuristic:
                    status, detail = heuristic
                elif self.reachable_at(port):
                    status, detail = ("reachable", "inbound request observed")
                retry_soon = status == "unknown" and probe.retry_soon
                await self._apply_reachability(
                    status, detail, port,
                    refuted=None if probe.verdict is None else probe.verdict is False)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.debug(f"Reachability check error: {e}")
            await self._rest(RETRY_UNKNOWN if retry_soon else 6 * 3600)

    def _say_path(self, friend_id: int, state: str) -> None:
        """The delivery path's state toward a friend, at info once per change
        (L3, as the verdict's line is): which step a message waits on reads
        from the log, without a line per attempt."""
        if self._path_said.get(friend_id) != state:
            self._path_said[friend_id] = state
            logger.info("Delivery to friend %s: %s", friend_id, state)

    async def _rest(self, seconds: float) -> None:
        """The verdict's cadence — cut short by a recheck, down to one
        question in PROBE_COOLDOWN from the master's last answer, whatever it
        said: a verdict spends its own cooldown for this key, and "no vantage"
        or a refusal, which spend none there, are not asked for oftener
        either. A recheck wanted within it is the probe at its end, one for
        all that asked meanwhile, so an address the DHT's voters cannot agree
        on, or a mapping a router gives and takes, costs the master one
        question a minute. A probe it did not answer spends nothing: the
        network just back is asked over at once."""
        try:
            await asyncio.wait_for(self._recheck.wait(), seconds)
        except asyncio.TimeoutError:
            pass
        await asyncio.sleep(max(0.0, self._probe_answered + relay_admit.PROBE_COOLDOWN - time.monotonic()))
        self._recheck.clear()

    # ------------------------------------------------------------------
    # Outbox
    # ------------------------------------------------------------------

    async def _push_pending_messages(self, friend_id: int, pubkey: str,
                                     messages: list[dict], peers: list[tuple]):
        """Push undelivered messages to a friend's peer, then hand whatever
        the direct path could not deliver to a relay.

        `peers` may legitimately be empty: an unreachable friend suppresses
        its own DHT announces, so "no known address" is the normal state for
        exactly the pair the relay exists for.
        """
        undelivered: list[dict] = []
        import aiohttp
        async with aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(ssl=pinned_ssl_context(pubkey)),
            timeout=aiohttp.ClientTimeout(total=10),
        ) as session:
            for idx, msg in enumerate(messages):
                msg_uuid = msg["message_uuid"]
                sent_at = _iso_utc(msg["timestamp"])
                try:
                    encrypted = self.store.encrypt_envelope(msg["content"], msg_uuid, sent_at, pubkey)
                except Exception as e:
                    logger.error(f"Encrypt failed for friend {friend_id}, message {msg_uuid}: {e}")
                    continue

                payload = {
                    "from_public_key": self.store.public_key_hex,
                    "encrypted": encrypted,
                    "timestamp": sent_at,
                    "message_uuid": msg_uuid,
                }

                delivered = False
                for ip, port in peers:
                    url = f"https://{fmt_addr(ip, port)}/api/chat/message"
                    try:
                        async with session.post(url, json=payload, allow_redirects=False) as resp:
                            if resp.status == 200:
                                await self._db(self.store.mark_delivered, msg["id"])
                                await self._note_peer_alive(friend_id, pubkey, ip, port)
                                self._say_path(friend_id, "delivered directly")
                                delivered = True
                                break
                            if resp.status == 403:
                                # This address is not our friend (a
                                # stranger on the LAN, or they haven't
                                # added us yet) — try the next candidate.
                                # Aborting here used to let any bystander
                                # answering first block delivery entirely.
                                logger.debug(f"Push rejected (403) by {ip}:{port}")
                                self._kept_refused(pubkey, msg)
                    except Exception:
                        pass
                if not delivered:
                    # Every address refused, timed out, or there were none
                    # at all. Later messages fare no better over the direct
                    # path — hand what's left to a relay.
                    logger.debug(f"No route to friend {friend_id} ({len(peers)} candidates tried)")
                    undelivered = messages[idx:]
                    break

        if undelivered:
            await self._relay_forward(friend_id, pubkey, undelivered)

    def _kept_refused(self, pubkey: str, msg: dict) -> None:
        """A message kept in the master's mailbox that the master refused on
        a direct push (it blocked or removed this node after the handshake):
        it stays "kept" (B92 Q7) — a support signal, said once."""
        uid = msg.get("message_uuid")
        if (msg.get("parked_at") and pubkey == master_node.MASTER_PUBKEY_HEX
                and uid not in self._refusals_said):
            self._refusals_said.add(uid)
            logger.warning("Message %s kept for Support was refused by the master (403)", uid)

    async def _mailbox_deposit(self, friend_id: int, messages: list[dict]) -> str:
        """The master's off-master fallback (Ф16): what the direct path could
        not deliver is parked, still E2E-encrypted, in the Worker mailbox the
        master drains when it is back. The Worker's acceptance is "kept",
        never "delivered" (B-92): the row is marked parked, and becomes
        delivered only on a proof — a direct push answered, the history pull
        that follows the master's ping on its drain or our next connect to
        it. A message already kept is not deposited again; a refusal (the
        mailbox full, a cap) leaves the rest waiting here. → the state said.

        The one place a drop is decided (SUPPORT-FIRST §1.3): only while the
        master has accepted the key this node signs with now. A `pending:`
        Support contact never gets here (the pass and the push skip it), and
        a node that rotated while the master was away waits for its notice —
        the drain keeps a message only from a key the master knows (§1.4)."""
        import aiohttp
        from desktop.p2p import mailbox_client
        ident = self._identity()
        if not ident:
            return "waiting for this node's identity"
        master_pubkey = master_node.MASTER_PUBKEY_HEX
        master = await self.master_contact()
        if master is None or not chat_wire.accepts_current_key(master.get("bound_identity"),
                                                              ident.public_key_hex):
            return "waiting for Support to accept this node's current key"
        outcome = "kept in the master's mailbox"
        # The voucher kept for our key. Which master keys sign one is the
        # Worker's to say (MASTER_VOUCHER_KEYS: after a planned rotation the
        # previous key's too), so one an older pin signed rides as well.
        voucher = await self._db(self.store.mail_voucher, ident.public_key_hex)
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15),
                                         connector=aiohttp.TCPConnector(ssl=tls_trust.context()),
                                         headers={"Accept-Encoding": "gzip"}) as session:
            for msg in messages:
                if not msg.get("message_uuid") or msg.get("parked_at"):
                    continue                       # pre-uuid rows stay on the direct path
                sent_at = _iso_utc(msg["timestamp"])
                try:
                    encrypted = self.store.encrypt_envelope(
                        msg["content"], msg["message_uuid"], sent_at, master_pubkey)
                except Exception as e:
                    logger.error(f"Encrypt for mailbox failed, message {msg['message_uuid']}: {e}")
                    outcome = "a message could not be sealed for the mailbox"
                    continue
                def drop(v):
                    return mailbox_client.deposit(
                        session, master_pubkey=master_pubkey,
                        sender_pubkey=self.store.public_key_hex, sign=ident.sign,
                        encrypted=encrypted, timestamp_iso=sent_at,
                        message_uuid=msg["message_uuid"], voucher=v,
                        worker_url=mailbox_client.WORKER_URL)
                result = await drop(voucher)
                if result.refusal == "invalid voucher" and voucher is not None:
                    # A key the Worker no longer takes signed it (a rotation
                    # because the old key may be known): forgotten, and this
                    # drop and the rest go without one, in the small share
                    logger.warning("The master's mailbox refused the voucher this node kept (%s…): "
                                   "forgotten, the drop goes without one", ident.public_key_hex[:16])
                    await self._db(self.store.forget_mail_voucher, voucher)
                    voucher = None
                    result = await drop(None)
                if not result.kept:                # the outbox keeps the rest
                    return (f"the master's mailbox refused it: {result.refusal}" if result.refusal
                            else "the master's mailbox is unreachable")
                if (result.answer or {}).get("voucher") == "expired":
                    # Alive by this node's clock, lapsed by the Worker's: the
                    # small share took it
                    outcome = "kept in the master's mailbox, its voucher lapsed at the Worker"
                await self._db(self.store.mark_parked, msg["id"])
                self._master_redial.set()
                logger.info("Message %s kept in the master mailbox", msg["message_uuid"][:8])
        return outcome

    async def _relay_forward(self, friend_id: int, friend_pubkey: str,
                             messages: list[dict]) -> None:
        """Deliver via a relay: the recipient holds an outbound stream to it,
        so a message reaches a node that accepts no inbound connections at
        all. The relay stores nothing and cannot fake success — delivery is
        the recipient's Ed25519 receipt, which we verify here before
        touching `delivered`."""
        if friend_pubkey == master_node.MASTER_PUBKEY_HEX:
            # The relay is the recipient, so no relay helps — the Worker
            # mailbox is the master's fallback (Ф16).
            self._say_path(friend_id, f"no direct route; {await self._mailbox_deposit(friend_id, messages)}")
            return

        relays = await self._resolve_relay_for(friend_pubkey)
        if not relays:
            self._say_path(friend_id, "no direct route; no relay available")
            return
        ident = self._identity()
        if not ident:
            return

        import aiohttp
        async with aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(),
            timeout=aiohttp.ClientTimeout(total=FORWARD_TIMEOUT),
        ) as session:
            for relay_pubkey, relay_peers, relay_row in relays:
                if await self._forward_via_relay(session, relay_pubkey, relay_peers, relay_row,
                                                 friend_id, friend_pubkey, messages, ident):
                    self._say_path(friend_id, "no direct route; delivered through a relay")
                    return
                # 409 / no receipt from THIS relay — the friend may hold a
                # live stream to the next one (K relays announce it in
                # parallel), so a dead candidate is a reason to move on,
                # not to give up the batch.
        self._say_path(friend_id, f"no direct route; none of {len(relays)} relay(s) delivered it")

    async def _forward_via_relay(self, session, relay_pubkey: str, relay_peers: list,
                                 relay_row, friend_id: int, friend_pubkey: str,
                                 messages: list, ident: ClientIdentity) -> bool:
        """Push the batch through one relay. True when at least one message
        got a verified receipt (the batch is 'placed' — remaining failures
        retry next cycle through the same resolution)."""
        delivered_any = False
        relay_ctx = pinned_ssl_context(relay_pubkey)
        for msg in messages:
            msg_uuid = msg["message_uuid"]
            try:
                encrypted = self.store.encrypt_envelope(
                    msg["content"], msg_uuid, _iso_utc(msg["timestamp"]), friend_pubkey)
            except Exception as e:
                logger.error(f"Encrypt failed for friend {friend_id}, message {msg_uuid}: {e}")
                continue
            ct_hash = hashlib.sha256(encrypted.encode("utf-8")).hexdigest()
            ts = int(time.time())
            payload = {
                "public_key_hex": ident.public_key_hex,
                "to_public_key": friend_pubkey,
                "ts": ts,
                "signature": ident.sign(
                    f"relay_forward:{ts}:{relay_pubkey}:{msg_uuid}"
                    f":{ct_hash}".encode("utf-8")).hex(),
                "envelope": {
                    "from_public_key": ident.public_key_hex,
                    "encrypted": encrypted,
                    "timestamp": _iso_utc(msg["timestamp"]),
                    "message_uuid": msg_uuid,
                },
            }
            for ip, port in relay_peers:
                url = f"https://{fmt_addr(ip, port)}/api/relay/forward"
                try:
                    async with session.post(url, json=payload, ssl=relay_ctx,
                                            allow_redirects=False) as resp:
                        if resp.status == 409:
                            # Recipient holds no stream to THIS relay — the
                            # rest of the batch fares no better here.
                            logger.debug("Relay %s:%s: recipient offline", ip, port)
                            return delivered_any
                        if resp.status != 200:
                            continue
                        data = await wire.read_json(resp, PEER_SMALL_CAP)
                        if relay_row:
                            await self._note_peer_alive(relay_row.get("id"), relay_pubkey, ip, port)
                    if not data.get("delivered"):
                        return delivered_any  # no receipt; retry next cycle
                    if verify_delivery_receipt(data.get("ack") or {}, friend_pubkey,
                                               msg_uuid, ct_hash):
                        await self._db(self.store.mark_delivered_by_uuid, msg_uuid)
                        delivered_any = True
                        logger.info("Relayed to %s… via %s:%s", friend_pubkey[:8], ip, port)
                    else:
                        logger.warning("Relay %s:%s returned an unverifiable "
                                       "delivery receipt — ignoring", ip, port)
                    break
                except Exception as e:
                    logger.debug(f"Relay forward via {ip}:{port}: {e}")
        return delivered_any

    async def _resolve_relay_for(self, friend_pubkey: str) -> list:
        """Every relay that can reach this friend, best first. Returns
        [(relay_pubkey, [(ip, port), ...], friend_row_or_None), ...].

        Phase D: the friend's own peer relays come from the SAME
        lookup_user candidates the direct path already fetched — a relay
        announces its client's invite, so a candidate whose /health
        identity is NOT the friend is a potential relay, proven by the
        VOUCHER: the friend's signature over {friend, relay, until}, which
        an impostor announcing someone else's invite cannot produce. The
        master closes the list as relay #0 — every node is its friend."""
        candidates: list = []
        friend = await self._db(self.store.get_friend_by_public_key, friend_pubkey)
        invite = (friend or {}).get("invite_code") or ""
        if friend and invite and self.dht:
            try:
                hits = await self.dht.lookup_user(invite)
            except Exception:
                hits = []
            # One endpoint per address first: fifty ports of one address
            # announcing the invite hide no relay behind them.
            for relay_pk, at in await relay_admit.proven_relays(hits, friend_pubkey,
                                                                invite=invite, limit=6):
                candidates.append((relay_pk, [at], None))

        if master_node.master_configured() and friend_pubkey != master_node.MASTER_PUBKEY_HEX:
            master = await self.master_contact()
            if master:
                peers = await self.find_friend_peers(master)
                if peers:
                    candidates.append((master_node.MASTER_PUBKEY_HEX, peers, master))
        return candidates

    def _deliver_now(self, friend_ids: set) -> None:
        """Push what is pending for these friends at once, on the stored
        message's own notice, beside the pass — which works through every
        pending friend in turn, an offline one's timeouts included. A friend
        a push is already under way for is pushed to again when it ends."""
        for fid in friend_ids:
            if fid in self._pushing:
                self._push_again.add(fid)
            else:
                self._pushing.add(fid)
                task = asyncio.ensure_future(self._push_to(fid))
                self._push_tasks.add(task)
                task.add_done_callback(self._push_tasks.discard)

    async def _pending_for(self, fid: int, with_kept: bool = False) -> list[dict]:
        """A friend's undelivered messages; those kept in the master's
        mailbox only `with_kept` — they wait for the master's stream, not for
        the pass or a push (_master_stream_connected)."""
        return [m for m in await self._db(self.store.get_pending_messages)
                if m["friend_id"] == fid and (with_kept or not m.get("parked_at"))]

    async def _push_to(self, fid: int) -> None:
        try:
            while self.running:
                self._push_again.discard(fid)
                pending = await self._pending_for(fid)
                if pending and pending[0]["public_key_hex"].startswith("pending:"):
                    self._say_path(fid, "waiting for the contact's first handshake")
                elif pending:
                    friend_info = {"id": fid, "invite_code": pending[0]["invite_code"],
                                   "public_key_hex": pending[0]["public_key_hex"],
                                   "username": ""}
                    peers = await self.find_friend_peers(friend_info)
                    await self._push_pending_messages(
                        fid, friend_info["public_key_hex"], pending, peers)
                if fid not in self._push_again:
                    break
        except Exception as e:
            # The pass delivers what this push did not.
            logger.warning(f"Immediate push to friend {fid} failed: {e}")
        finally:
            self._pushing.discard(fid)

    async def _pass_loop(self):
        """The pass over every friend with pending messages: push, then the
        first history pull of the session.

        It wakes on NOTIFY sautium_chat (chat_notes). The
        60 s timeout is EXISTING code, moved as it was (B91-DESIGN §2.6):
        what it retries without an event is a friend coming back online that
        this node cannot observe — they cannot reach us, so only our retry
        through their relays delivers. A friend with nothing pending costs
        nothing, and a message kept in the master's mailbox is not retried
        here: the master's stream connecting is its event. Replacing it by a per-friend backoff is a behaviour change
        of its own (BACKLOG B-98's follow-up).

        Hybrid (pull + push):
          1. Push undelivered messages (normal offline delivery).
          2. Pull history once per session (identity restoration, catching
             up); a friend that refuses with 403 has not added us — they
             pull when ready.
        """
        while self.running:
            try:
                await asyncio.wait_for(self._notify.wait(), timeout=60)
                self._notify.clear()
            except asyncio.TimeoutError:
                pass
            if not self.running:
                break
            try:
                await self._pass_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"chat pass failed: {e}")

    async def _pass_once(self) -> None:
        pending = await self._db(self.store.get_pending_messages)
        # Unique friends with undelivered messages — not one a push is
        # already under way for (_deliver_now): two at once deliver one
        # message twice.
        seen_friends: set[int] = set()
        for msg in pending:
            fid = msg["friend_id"]
            if fid in seen_friends or fid in self._pushing or msg.get("parked_at"):
                continue
            seen_friends.add(fid)
            try:
                await self._pass_friend(fid, msg["public_key_hex"], msg["invite_code"])
            except _DB_AWAY:
                raise
            except Exception as e:
                # What one friend's node answers costs the others nothing
                logger.warning(f"chat pass: friend {fid} is left for the next one: "
                               f"{type(e).__name__}")

    async def _pass_friend(self, fid: int, pubkey: str, invite_code: str) -> None:
        if pubkey.startswith("pending:"):
            self._say_path(fid, "waiting for the contact's first handshake")
            return
        friend_info = {"id": fid, "invite_code": invite_code,
                       "public_key_hex": pubkey, "username": ""}
        # No return on an empty peer list: an unreachable friend
        # suppresses its own DHT announces, so "no address" is exactly
        # the case the relay fallback exists for — _push_pending_messages
        # degrades correctly, its direct loop just does not run.
        peers = await self.find_friend_peers(friend_info)

        still_pending = await self._pending_for(fid)
        if still_pending:
            await self._push_pending_messages(fid, pubkey, still_pending, peers)

        if peers and fid not in self._history_synced_friends:
            self._history_synced_friends.add(fid)
            await self._sync_chat_history(friend_info, peers)
            # Still undelivered — refresh the peer cache so the next
            # pass does a fresh LAN/DHT lookup.
            if await self._pending_for(fid):
                await self.find_friend_peers(friend_info, refresh=True)
