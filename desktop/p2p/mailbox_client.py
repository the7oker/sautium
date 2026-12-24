"""Master mailbox — the off-master fallback for messages TO the master
(P2P-SYNC-INTEGRITY.md § "Defense strategy", plan Ф16).

The master is the one node every install talks to (auto-friend, support
token, relay #0), which makes "the master is offline" and "the master is
being blocked" the same failure: a message for it sits in the sender's
outbox until BOTH ends are online at once. The Worker mailbox breaks that
coupling. When the direct path finds no route the sender parks the
ordinary chat wire payload — NaCl Box ciphertext to the master's chat key,
the Worker never sees plaintext — at `POST /mailbox`, signed with its own
key (`mailbox:v1:{to}:{message_uuid}:{timestamp}:{sha256(encrypted)}`)
and gated by a birth certificate issued there (no free keys) plus per-IP,
per-sender and global caps. Acceptance is "kept", not delivery (since
2026-11-17, B-92): the sender marks its row parked, and delivered only on a
proof — the master pings the sender's stream after its drain stores the
message, and the sender's history pull shows it; the master dedups by
`message_uuid` exactly as it does on the direct path.

The master drains on an EVENT, not a timer: it holds an outbound WebSocket
to `GET /mailbox/wake` (a hibernating socket on the mailbox's Durable
Object) and receives "mail" whenever something is stored; it drains on
that and on every (re)connect, imports each message through the same
`handle_incoming` the peer surface uses, then acks by id. A message the
import refuses is dropped and acked with its page; an import that could not
be made (the database did not answer) leaves the page unacked, to be read
again. Nothing here polls; a lost socket reconnects with backoff.

The same socket says "guard" when the Worker's mail guard shuts or opens
(MAIL-BOUNCE-1: too many of the network's letters came back, so new
addresses get theirs slowly); the master reads its state then and at every
connect (`GET /mail-guard`), and hands it to its support desk.

The sender's half is shared by the launcher and the Docker backend; the
drain runs on the master's backend alone (backend/main.py).
"""

import asyncio
import hashlib
import logging
import time
from typing import Callable, NamedTuple, Optional

from desktop import tls_trust

logger = logging.getLogger(__name__)

WORKER_URL = "https://sautium-verify.sautium.workers.dev"
RECONNECT_MIN_S = 5.0
RECONNECT_MAX_S = 300.0
WS_HEARTBEAT_S = 30.0
GUARD_READ_TIMEOUT_S = 5.0      # mail that comes meanwhile waits for it

Signer = Callable[[bytes], bytes]      # raw Ed25519 signature over raw bytes


def deposit_signature(sign: Signer, master_pubkey: str, message_uuid: str,
                      timestamp_iso: str, encrypted: str) -> str:
    digest = hashlib.sha256(encrypted.encode("utf-8")).hexdigest()
    message = f"mailbox:v1:{master_pubkey.lower()}:{message_uuid}:{timestamp_iso}:{digest}"
    return sign(message.encode("utf-8")).hex()


class Deposit(NamedTuple):
    """What the mailbox made of one drop: `kept` with the Worker's answer
    ({stored, id} | {duplicate}); else its `refusal` (the error it named),
    or neither when it did not answer — the message then stays in the
    outbox, and the client says which (its delivery path's state)."""
    kept: bool
    answer: Optional[dict]
    refusal: Optional[str]


async def deposit(session, *, master_pubkey: str, sender_pubkey: str, sign: Signer,
                  encrypted: str, timestamp_iso: str, message_uuid: str,
                  voucher: Optional[dict] = None, worker_url: str = WORKER_URL) -> Deposit:
    """Park one chat payload for the master, with the master's voucher for
    the sender when it holds one (SUPPORT-FIRST §2: the mailbox's main
    share; without, a small one). An older Worker ignores the field."""
    payload = {
        "to": master_pubkey.lower(),
        "from_public_key": sender_pubkey.lower(),
        "encrypted": encrypted,
        "timestamp": timestamp_iso,
        "message_uuid": message_uuid,
        "signature": deposit_signature(sign, master_pubkey, message_uuid, timestamp_iso, encrypted),
    }
    if voucher:
        payload["voucher"] = voucher
    try:
        async with session.post(f"{worker_url}/mailbox", json=payload) as resp:
            body = await resp.json(content_type=None)
            if resp.status == 200:
                return Deposit(True, body, None)
            error = body.get("error") if isinstance(body, dict) else None
            logger.debug("mailbox refused %s: %s %s", message_uuid[:8], resp.status, body)
            return Deposit(False, None, error if isinstance(error, str) else f"HTTP {resp.status}")
    except Exception as e:                       # network — the outbox keeps the message
        logger.debug("mailbox unreachable: %s", e)
    return Deposit(False, None, None)


class MasterMailbox:
    """The master's side: wake socket + drain + ack."""

    def __init__(self, pubkey_hex: str, sign: Signer,
                 on_message: Callable[[dict], object], *,
                 on_guard: Optional[Callable[[Optional[dict]], object]] = None,
                 peer_port: Optional[int] = None,
                 worker_url: str = WORKER_URL, clock: Callable[[], float] = time.time,
                 on_connected: Optional[Callable[[], None]] = None):
        """`on_message(m)` runs in a worker thread (it hits the DB) for every
        drained message: {message_uuid, from_public_key, encrypted,
        timestamp, received_at, id}. Raising skips the ack — the batch is
        served again on the next drain. `on_guard(state)`, in a worker
        thread too, takes the mail guard as it was read: the Worker's answer
        while it is shut, None while it is open. `peer_port` (the master's public
        peer port) makes every wake connect double as the master ADDRESS
        HINT the Worker serves at /master-hint — the port rides inside the
        signature (see the Worker's replay guard). `on_connected()`: the wake
        socket connected, on the loop: the internet answers, and on the
        master, which holds no stream to anyone, no other event says so."""
        self.pubkey = pubkey_hex.lower()
        self._sign = sign
        self._on_message = on_message
        self._on_guard = on_guard
        self._peer_port = peer_port
        self._worker_url = worker_url
        self._clock = clock
        self._on_connected = on_connected
        self._drain_lock = asyncio.Lock()
        self.drained_total = 0
        self.connected = False

    def _signed_query(self, label: str, extra: Optional[str] = None) -> str:
        ts = str(int(self._clock()))
        message = f"{label}:v1:{ts}" if extra is None else f"{label}:v1:{ts}:{extra}"
        sig = self._sign(message.encode("utf-8")).hex()
        return f"public_key_hex={self.pubkey}&ts={ts}&signature={sig}"

    async def drain(self, session) -> int:
        """Import everything parked, page by page, acking each page after its
        messages were handed to on_message. Returns the number imported."""
        imported = 0
        async with self._drain_lock:
            after = 0
            while True:
                q = self._signed_query("mailbox-drain", str(after))
                async with session.get(f"{self._worker_url}/mailbox?{q}&after={after}") as resp:
                    body = await resp.json(content_type=None)
                    if resp.status != 200:
                        logger.warning("mailbox drain refused: %s %s", resp.status, body)
                        return imported
                messages = body.get("messages") or []
                if not messages:
                    return imported
                for m in messages:
                    await asyncio.to_thread(self._on_message, m)
                imported += len(messages)
                self.drained_total += len(messages)
                last_id = int(messages[-1]["id"])
                q = self._signed_query("mailbox-ack", str(last_id))
                async with session.delete(f"{self._worker_url}/mailbox?{q}&upto={last_id}") as resp:
                    if resp.status != 200:
                        logger.warning("mailbox ack refused: %s", resp.status)
                        return imported
                logger.info("mailbox: %d message(s) drained", len(messages))
                after = last_id
                if not body.get("more"):
                    return imported

    async def read_guard(self, session) -> None:
        """Hand the mail guard's state to `on_guard`. A Worker that keeps
        none (an older one, or one with no webhook secret: 404) has it open;
        one that cannot be read leaves the last word standing, and the
        socket up."""
        if self._on_guard is None:
            return
        import aiohttp
        try:
            async with session.get(f"{self._worker_url}/mail-guard?{self._signed_query('mail-guard')}",
                                   timeout=aiohttp.ClientTimeout(total=GUARD_READ_TIMEOUT_S)) as resp:
                state = await resp.json(content_type=None) if resp.status == 200 else None
                if resp.status not in (200, 404):
                    logger.warning("mail guard not read: HTTP %s", resp.status)
                    return
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            logger.warning("mail guard not read: %s", type(e).__name__)
            return
        await asyncio.to_thread(self._on_guard, state if isinstance(state, dict) and state.get("shut") is True else None)

    async def run(self, running: Callable[[], bool]) -> None:
        """Hold the wake socket while `running()`; drain and read the mail
        guard on connect, each again on its word ("mail", "guard");
        reconnect with backoff."""
        import aiohttp
        backoff = RECONNECT_MIN_S
        while running():
            try:
                # gzip only: aiohttp advertises brotli whenever a Brotli module is
                # importable, and an old Brotli beside a new aiohttp cannot decode
                # what the edge then sends (seen on the dev host).
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, sock_connect=15),
                                                 connector=aiohttp.TCPConnector(ssl=tls_trust.context()),
                                                 headers={"Accept-Encoding": "gzip"}) as session:
                    q = self._signed_query("mailbox-wake",
                                           str(self._peer_port) if self._peer_port else None)
                    if self._peer_port:
                        q += f"&peer_port={self._peer_port}"
                    # Its close is said and its answer not waited for: the
                    # node's stop cancels this task, and cancelled outside a
                    # receive (a drain under way) the close waited up to
                    # aiohttp's ws_close, ten seconds, for an answer a mapping
                    # dropped under the socket never brings (B-155)
                    async with session.ws_connect(f"{self._worker_url}/mailbox/wake?{q}",
                                                  heartbeat=WS_HEARTBEAT_S,
                                                  timeout=aiohttp.ClientWSTimeout(ws_close=0)) as ws:
                        self.connected = True
                        backoff = RECONNECT_MIN_S
                        logger.info("mailbox wake socket connected")
                        if self._on_connected is not None:
                            self._on_connected()
                        await self.drain(session)
                        await self.read_guard(session)
                        async for msg in ws:
                            if msg.type == aiohttp.WSMsgType.TEXT and msg.data == "mail":
                                await self.drain(session)
                            elif msg.type == aiohttp.WSMsgType.TEXT and msg.data == "guard":
                                await self.read_guard(session)
                            elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                                break
            except asyncio.CancelledError:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
                logger.debug("mailbox wake socket: %s", e)
            except Exception as e:
                # Not the network: a page that was not imported, or the mail
                # guard's state not taken. Mail waits behind it, so it is
                # said; its words may quote a message
                logger.warning("mailbox: what came was not taken in (%s) — not acked, read again "
                               "at the next connect", type(e).__name__)
            finally:
                self.connected = False
            if not running():
                return
            await asyncio.sleep(backoff)
            backoff = min(RECONNECT_MAX_S, backoff * 2)
