"""Peer-facing chat + relay endpoints for the Docker peer surface (p2p_app).

MIRRORS the chat handlers in desktop/p2p/sync_server.py — keep the wire
contracts in step. The /api/relay/* namespace is the proxy-agnostic relay
protocol: today this node (the master) is relay #0; Phase D lets any
reachable peer serve the identical contract.

Auth model per endpoint:
- handshake: invite-code<->pubkey binding always; the token/grant paths add
  a MANDATORY timestamp-bound guest signature, because they bypass the
  mutual-add consent check and must prove key possession instead.
- message:  sender must be a known, non-blocked friend with can_message.
- history:  timestamp-bound signature + friend + can_message.
- wake-stream / probe-connect: timestamp-bound signature + friend.
Timestamps are unix seconds within ±chat_wire.TS_WINDOW (mirrors the HMAC replay
window on 8800). This router runs behind p2p_app's per-IP rate limiter.
"""

import asyncio
import hashlib
import json
import logging
import threading
import time
from typing import Optional

import psycopg2
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

import invite_tokens
from config import settings
from db_pool import db_query_one, get_conn, in_chat_lane
from p2p_chat import MAX_ENCRYPTED_CHARS, get_peer_chat
from p2p_identity import load_signing_key, resolve_identity, verify_invite_code, witness_recorder
from serving import EventStream
from desktop.p2p import chat_wire, relay_admit, wire
from desktop.p2p.chat_wire import (FORWARD_ACK_TIMEOUT, RELAY_HEADER, delivery_payload,
                                 voucher_payload)
from desktop.p2p.wake_registry import WakeRegistry, valid_instance

logger = logging.getLogger(__name__)

chat_router = APIRouter(prefix="/api/chat", tags=["peer-chat"])
relay_router = APIRouter(prefix="/api/relay", tags=["peer-relay"])

# Token friendships accepted in any hour, all tokens together — sized for an
# announcement's newcomers, each of whom has mined its own identity proof.
TOKEN_FRIENDS_PER_HOUR = 600
PROBE_COOLDOWN = 60            # seconds per pubkey
# Forwarding: how many forwards one sender may have in flight (how long one
# waits for the recipient's signed receipt is chat_wire.FORWARD_ACK_TIMEOUT). The envelope
# queue per stream (wake_registry.QUEUE_MAX) is the ONLY resource a relay
# spends per client — it stores nothing.
FORWARD_INFLIGHT_PER_SENDER = 10
# Peer-relay caps (Phase D) — mirror desktop/p2p/sync_server.py, where the
# adaptive-cap rationale lives.
RELAY_CAP_BASE = 20
RELAY_CAP_MAX = 100
RELAY_CAP_STEP = 20


def _err(message: str, status: int) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


async def _json_body(request: Request) -> Optional[dict]:
    """The request's JSON object, or None for one wire.json_object refuses.
    p2p_app's guard has already bounded the body; it is parsed on the chat
    lane."""
    raw = await request.body()

    def parse():
        try:
            return wire.json_object(raw)
        except wire.WireError:
            return None

    return await in_chat_lane(parse)


_gate = None


def _identity_gate():
    """Lazy: the asyncio semaphore inside is born on the serving loop.
    Note: behind the Docker bridge every peer shares one client address, so
    the per-address failure backstop acts as a global one here — bounded
    verifier spend on forged proofs, at the price of a shared bucket."""
    global _gate
    if _gate is None:
        import birth_authority
        from desktop.p2p import identity_registry
        _gate = identity_registry.IdentityGate(get_conn, birth_authority.verify_certificate)
    return _gate


def _verify_ed25519(pubkey_hex: str, message: str, sig_hex: str) -> bool:
    from desktop.node_identity import verify_signature
    try:
        return verify_signature(message.encode("utf-8"), bytes.fromhex(sig_hex), pubkey_hex)
    except (ValueError, TypeError):
        return False


def _find_friend_for_handshake(invite_code: str, pubkey: str) -> Optional[dict]:
    """Match by the current pubkey OR invite code — the last catches
    `pending:` stubs this node's operator pre-added manually. A rotated-away
    key matches nothing (mirror of the launcher)."""
    return db_query_one("""
        SELECT id, username, public_key_hex, invite_code, is_blocked,
               source::text AS source, join_token_id,
               upper(encode(key_fingerprint, 'hex')) AS key_fingerprint
          FROM friends
         WHERE public_key_hex = %s OR invite_code = %s
         ORDER BY public_key_hex = %s DESC
         LIMIT 1
    """, (pubkey, invite_code, pubkey))


# ---------------------------------------------------------------------------
# Wake registry — who holds a live wake stream to this relay
# ---------------------------------------------------------------------------

_wake = WakeRegistry()


def close_relay_clients() -> None:
    """End every stream a voucher holds a slot on — the relay switch went
    off. Each client subscribes again and meets the switch: a friend gets
    its chat stream back, a stranger a refusal."""
    with _relay_lock:
        keys = list(_relay_clients)
    for pubkey in keys:
        _wake.close(pubkey)


def limit_wake_streams(n: int) -> None:
    """The most wake streams this surface holds at once — the peer server's
    share of its connection ceiling (main._serve_p2p)."""
    _wake.max_streams = n

# Peer-relay clients (Phase D): pubkey -> {invite_code, until, signature}.
# In-memory on purpose — a relay restart drops the registry and every
# client re-issues its voucher on reconnect. The announce hooks are wired
# by main.py to DHTService.announce_client / withdraw_client (the invite and
# the key).
_relay_clients: dict = {}
_relay_lock = threading.Lock()
_relay_cap = RELAY_CAP_BASE
_client_announce_cb = None
_client_withdraw_cb = None
# The checks beside a voucher's slot (desktop/p2p/relay_admit.py): whether
# the client needs a relay, and how many others carry its key. main.py hands
# it the DHT's replies to the announces made for clients.
admissions = relay_admit.Admissions(
    own_pubkey=lambda: (resolve_identity(settings) or {}).get("public_key_hex", ""),
    own_addresses=lambda: _own_addresses())


def set_client_announce_cbs(announce, withdraw) -> None:
    global _client_announce_cb, _client_withdraw_cb
    _client_announce_cb = announce
    _client_withdraw_cb = withdraw


def relay_client_count() -> int:
    with _relay_lock:
        clients = set(_relay_clients)
    return sum(1 for k in _wake.keys() if k in clients)


_relay_count_said = 0


def _relay_clients_changed() -> None:
    """A voucher's stream came or went (the peer surface's loop): the Sync
    screen's "Relaying for" row is told when the number it shows moved — a
    key's next stream over its last, or one node of an account leaving
    while another stays, moves nothing. On the events the screen's other
    network rows ride (routers.settings, the identity subscribers): neither
    the Library nor the guidance trail reads this number. Until 2026-11-24
    the row changed at whatever woke the page next."""
    global _relay_count_said
    count = relay_client_count()
    if count == _relay_count_said:
        return
    _relay_count_said = count
    from routers.settings import notify_identity_subscribers
    notify_identity_subscribers()


def relay_has_room() -> bool:
    return relay_client_count() < _relay_cap


def adapt_relay_cap(other_relays_visible: bool) -> bool:
    """One adaptive-cap step — mirror of SyncServer.adapt_relay_cap, see the
    rationale there. Returns True when the cap changed."""
    global _relay_cap
    clients = relay_client_count()
    if clients >= _relay_cap and not other_relays_visible \
            and _relay_cap < RELAY_CAP_MAX:
        _relay_cap = min(_relay_cap + RELAY_CAP_STEP, RELAY_CAP_MAX)
        logger.info("relay cap raised to %d (no other relays visible)",
                    _relay_cap)
        return True
    if clients < RELAY_CAP_BASE and other_relays_visible \
            and _relay_cap > RELAY_CAP_BASE:
        _relay_cap = max(RELAY_CAP_BASE, clients)
        logger.info("relay cap decayed to %d", _relay_cap)
        return True
    return False


def ping_wake(pubkey: str, kind: str = "message") -> None:
    """Thread-safe: signal every stream of `pubkey`. No-op when offline —
    they catch up with the connect-time history sync."""
    _wake.ping(pubkey, kind)


def ping_wake_by_friend_id(friend_id: int, kind: str = "message") -> None:
    """For the LISTEN thread: resolve the friend's pubkey only when someone
    is actually subscribed."""
    if not _wake.keys():
        return
    row = db_query_one(
        "SELECT public_key_hex FROM friends WHERE id = %s", (friend_id,))
    if row:
        ping_wake(row["public_key_hex"], kind)


def push_frame(pubkey: str, frame: dict) -> bool:
    """Thread-safe: queue one typed frame on every stream of `pubkey`.
    False when the key holds none right now — the caller keeps the payload
    and pushes again when a node subscribes (set_subscribe_hook)."""
    return _wake.push_frame(pubkey, frame)


_subscribe_hook = None


def set_subscribe_hook(cb) -> None:
    """`await cb(pubkey)` runs on the serving loop right after a wake
    stream is registered — the moment payloads parked for that node can
    be pushed (routers/peer_diag.on_wake_subscribed)."""
    global _subscribe_hook
    _subscribe_hook = cb


# ---------------------------------------------------------------------------
# Handshake (classic + token + grant-recovery paths)
# ---------------------------------------------------------------------------

def _witness_handshake(body: dict, peer_pubkey: str) -> None:
    """An accepted token or grant handshake is a sighting of the guest when
    it carried its certificate (desktop/p2p/witness.py) — the guest's
    signature was checked, the use was burned. Never the classic mutual-add
    path: signed since 2026-11-03, it carries no certificate, and a sighting
    there is not one of the channels witness.py counts. Mirrors
    sync_server._witness_handshake."""
    cert = body.get("birth_cert")
    if isinstance(cert, dict):
        witness_recorder(settings).note(cert, "handshake", peer_pubkey)


# What _handshake answers for a token whose guest must prove its identity
# first: that check is the serving loop's (chat_handshake).
_GATED = object()


@chat_router.post("/handshake")
async def chat_handshake(request: Request):
    body = await _json_body(request)
    if body is None:
        return _err("invalid JSON", 400)
    answer = await in_chat_lane(_handshake, body)
    if answer is not _GATED:
        return answer
    # Identity gate BEFORE the use is burned (mirror of sync_server):
    # certificate v2 + the mined proof for method:pow, verified once and
    # cached in p2p_identities; "busy" → 503 with Retry-After. Awaited here,
    # where its semaphore lives, between two chat-lane steps: a lane thread
    # never waits out the gate's queue.
    admission = await _identity_gate().admit(
        body["public_key_hex"], body.get("birth_cert") or {}, body.get("identity_proof"),
        request.client.host if request.client else None)
    if admission.status != "verified":
        headers = ({"Retry-After": str(admission.retry_after)}
                   if admission.retry_after else None)
        return JSONResponse({"error": admission.detail},
                            status_code=admission.http_status, headers=headers)
    return await in_chat_lane(_token_accept, body)


def _mail_voucher(peer_pubkey: str) -> Optional[dict]:
    """The master's voucher for its Worker mailbox, for a key it takes mail
    from (identity_registry.takes_mail_voucher), or None: never on another
    node (SUPPORT-FIRST §2.3). Mirrored by desktop/p2p/sync_server."""
    from desktop.p2p import identity_registry
    from desktop.p2p import master_node as role
    if not role.is_master():
        return None
    with get_conn() as conn:
        if not identity_registry.takes_mail_voucher(conn, peer_pubkey):
            return None
    return chat_wire.make_mail_voucher(load_signing_key(settings).sign, peer_pubkey)


def _accepted(ident: dict, peer_pubkey: str, grant_out=None) -> JSONResponse:
    payload = {
        "accepted": True,
        "public_key_hex": ident["public_key_hex"],
        "username": ident["username"],
        "invite_code": ident["invite_code"],
    }
    if grant_out:
        payload["grant"] = grant_out
    voucher = _mail_voucher(peer_pubkey)
    if voucher:
        payload["mail_voucher"] = voucher
    return JSONResponse(payload)


def _minted(ident: dict, tid: str, rights: list, peer_pubkey: str):
    return invite_tokens.sign_grant(
        load_signing_key(settings), tid, rights, peer_pubkey, ident["public_key_hex"])


def _token_accept(body: dict) -> JSONResponse:
    """A token's use spent on a guest that passed every check before it —
    the hour's ceiling the last of them."""
    svc = get_peer_chat()
    ident = resolve_identity(settings)
    if svc is None or not ident:
        return _err("no account configured", 503)
    peer_pubkey, peer_invite = body["public_key_hex"], body["invite_code"]
    peer_username, token_id = body.get("username", ""), body["token_id"]
    # The hour's ceiling before the use is spent: a refusal burns nothing
    # of the token.
    recent = db_query_one(
        "SELECT count(*) AS c FROM friends"
        " WHERE source = 'token' AND added_at > NOW() - INTERVAL '1 hour'")
    if recent and recent["c"] >= TOKEN_FRIENDS_PER_HOUR:
        return JSONResponse({"error": "token accept rate exceeded"},
                            status_code=429, headers={"Retry-After": "300"})
    with get_conn() as conn:
        tok = invite_tokens.consume_token(conn, token_id)
    if tok is None:
        return _err("token invalid", 403)

    fid = svc.add_friend(peer_pubkey, peer_invite, peer_username,
                         source="token", source_token_id=token_id)
    with get_conn() as conn:
        invite_tokens.snapshot_rights(conn, fid, tok["rights"])
    if tok["welcome_message"]:
        svc.store_message(fid, "out", tok["welcome_message"],
                          delivered=True)
    svc.update_friend_last_seen(peer_pubkey)
    logger.info("Token handshake accepted from %s (%s...)",
                peer_username, peer_pubkey[:16])
    _witness_handshake(body, peer_pubkey)
    return _accepted(ident, peer_pubkey, _minted(ident, token_id, tok["rights"], peer_pubkey))


def _handshake(body: dict):
    """The handshake on the chat lane, up to a token's identity gate: an
    answer, or _GATED for chat_handshake to take on."""
    svc = get_peer_chat()
    ident = resolve_identity(settings)
    if svc is None or not ident:
        return _err("no account configured", 503)
    peer_pubkey = body.get("public_key_hex", "")
    peer_username = body.get("username", "")
    peer_invite = body.get("invite_code", "")
    if not isinstance(peer_pubkey, str) or not isinstance(peer_invite, str) \
            or not isinstance(peer_username, str):
        return _err("invalid JSON", 400)
    if not peer_pubkey or not peer_invite:
        return _err("missing public_key_hex or invite_code", 400)
    if not verify_invite_code(peer_invite, peer_pubkey):
        return _err("invite code mismatch", 403)

    presents = chat_wire.presented(body)
    if presents is None:
        return _err("invalid JSON", 400)
    token_id, grant_in = presents

    # Token/grant paths bypass mutual-add — require a fresh guest signature.
    if token_id or grant_in:
        ts = body.get("ts")
        if not chat_wire.fresh(ts):
            return _err("stale timestamp", 403)
        label = "token_handshake" if token_id else "grant_handshake"
        tid = token_id or grant_in["token_id"]
        signed = f"{label}:{int(ts)}:{tid}:{ident['invite_code']}"
        if not _verify_ed25519(peer_pubkey, signed, body.get("signature", "")):
            return _err("invalid signature", 403)
    # The classic path too: nothing is read, written or answered for a
    # handshake its key did not sign, for this node, just now (mirror of
    # desktop/p2p/sync_server.handle_chat_handshake).
    elif not chat_wire.handshake_signed(
            body, ident["public_key_hex"],
            lambda pk, message, sig: _verify_ed25519(pk, message.decode("utf-8"), sig)):
        return _err("handshake signature required", 403)

    # One answer for a blocked key, an unknown one and a key that is not
    # the one a contact was made with: the status tells nothing of who this
    # node knows.
    refused = JSONResponse({"accepted": False, "error": "not accepted"}, status_code=403)
    match = _find_friend_for_handshake(peer_invite, peer_pubkey)
    if match and match["is_blocked"]:
        return refused
    # A pending contact bound to a fingerprint answers to the key it names
    # alone, on every path: nothing is spent or written for another one.
    if (match and match["public_key_hex"].startswith("pending:")
            and not chat_wire.binds(match["key_fingerprint"], peer_pubkey)):
        return refused
    resolved = (match if match
                and match["public_key_hex"] == peer_pubkey else None)

    # -- idempotent re-accept: friendship already established ---------------
    # The grant is signed with the snapshot the accept made and a token id
    # this node knows the friend by (invite_tokens.reaccept_terms), never
    # with what the guest presents now.
    if resolved is not None and (token_id or grant_in):
        with get_conn() as conn:
            tid, rights = invite_tokens.reaccept_terms(conn, resolved["id"], grant_in,
                                                       ident["public_key_hex"], peer_pubkey)
        svc.update_friend_last_seen(peer_pubkey)
        _witness_handshake(body, peer_pubkey)
        return _accepted(ident, peer_pubkey, _minted(ident, tid, rights, peer_pubkey) if tid else None)

    if token_id:
        with get_conn() as conn:
            requires_cert = invite_tokens.token_requires_cert(conn, token_id)
        if requires_cert is None:
            return _err("token invalid", 403)
        return _GATED if requires_cert else _token_accept(body)

    if grant_in:
        # Recovery: our own signature over their grant replaces the friends
        # row this device never had (or lost with the previous device).
        if not invite_tokens.verify_grant(grant_in, ident["public_key_hex"]):
            return _err("invalid grant", 403)
        if grant_in.get("guest_pubkey", "").lower() != peer_pubkey.lower():
            return _err("grant subject mismatch", 403)
        with get_conn() as conn:
            revoked = invite_tokens.token_revoked(conn, grant_in["token_id"])
        if revoked is True:
            return _err("token revoked", 403)
        # FK-safe: reference the token row only when it exists locally.
        src_tid = grant_in["token_id"] if revoked is not None else None
        fid = svc.add_friend(peer_pubkey, peer_invite, peer_username,
                             source="token", source_token_id=src_tid)
        with get_conn() as conn:
            invite_tokens.snapshot_rights(conn, fid,
                                          grant_in.get("rights", []))
        svc.update_friend_last_seen(peer_pubkey)
        logger.info("Grant recovery accepted from %s (%s...)",
                    peer_username, peer_pubkey[:16])
        _witness_handshake(body, peer_pubkey)
        return _accepted(ident, peer_pubkey, _minted(ident, grant_in["token_id"],
                                                     grant_in.get("rights", []), peer_pubkey))

    # -- classic path: mutual-add consent (mirror of sync_server) -----------
    # A friend held under this key: presence only — never its name or
    # invite string, which stay as the contact was made.
    if resolved is not None:
        svc.update_friend_last_seen(peer_pubkey)
        return _accepted(ident, peer_pubkey)
    # The operator's own pending contact for this invite code, and only
    # that: a token stub resolves through our token handshake, and a
    # contact already made with another key gets no second row.
    if (match is None or not match["public_key_hex"].startswith("pending:")
            or match["join_token_id"]):
        logger.info("Handshake refused from %s (%s...) — no contact for this"
                    " key", peer_username, peer_pubkey[:16])
        return refused
    svc.add_friend(peer_pubkey, peer_invite, peer_username)
    svc.update_friend_last_seen(peer_pubkey)
    logger.info("Handshake accepted from %s (%s...)",
                peer_username, peer_pubkey[:16])
    return _accepted(ident, peer_pubkey)


# ---------------------------------------------------------------------------
# Message + history (guest-initiated; this node never pushes outbound)
# ---------------------------------------------------------------------------

@chat_router.post("/message")
async def chat_message(request: Request):
    body = await _json_body(request)
    if body is None:
        return _err("invalid JSON", 400)
    return await in_chat_lane(_message, body)


def _message(body: dict) -> JSONResponse:
    svc = get_peer_chat()
    if svc is None:
        return _err("chat not available", 503)
    sender_pubkey = body.get("from_public_key", "")
    encrypted = body.get("encrypted", "")
    timestamp = body.get("timestamp", "")
    message_uuid = body.get("message_uuid", "")
    if not all(isinstance(v, str) for v in (sender_pubkey, encrypted, timestamp, message_uuid)):
        return _err("invalid JSON", 400)
    if not sender_pubkey or not encrypted or not timestamp:
        return _err("missing fields", 400)
    if len(encrypted) > MAX_ENCRYPTED_CHARS:
        return _err("message too large", 413)

    if svc.friend_for_key(sender_pubkey) is None:
        return _err("not permitted", 403)
    with get_conn() as conn:
        if not invite_tokens.friend_has_right(conn, sender_pubkey,
                                              "can_message"):
            return _err("not permitted", 403)

    result = svc.handle_incoming(sender_pubkey, encrypted, timestamp,
                                 message_uuid=message_uuid or None)
    if result is None:
        return _err("rejected", 403)
    # The insert trigger NOTIFYs sautium_chat → the 8800 UI SSE wakes.
    return JSONResponse({"status": "delivered"})


def mailbox_import(m: dict) -> None:
    """One message drained from the master's Worker mailbox (Ф16) — the same
    checks as /message above, minus the transport: friendship right, size,
    handle_incoming (dedup by message_uuid, decrypt, store → the insert
    trigger wakes the UI). A refused message is dropped, not retried: the
    mailbox is a parking lot for the direct path, not a second protocol. So
    is one whose content the database refuses: it would be refused again, and
    the page it is in holds other people's mail. A database that did not
    answer refuses nothing: that raises, the page is not acked, and the next
    drain reads it again.

    A message stored fresh pings its sender's own streams here (B-92): the
    sender pulls history, as on any frame from the master, and its row kept
    in the mailbox becomes delivered at once. The ping writes nothing and
    carries nothing; it goes only to the key that signed the deposit. A
    sender offline now learns at its next connect (the connect-time pull)."""
    svc = get_peer_chat()
    if svc is None:
        raise RuntimeError("chat not available")          # skips the ack → served again later
    fields = ("from_public_key", "encrypted", "timestamp", "message_uuid")
    if not all(isinstance(m.get(k) or "", str) and wire.storable(m.get(k)) for k in fields):
        logger.warning("mailbox: message %s is not written as one, dropped", m.get("id"))
        return
    sender_pubkey, encrypted, timestamp, message_uuid = (m.get(k) or "" for k in fields)
    if len(encrypted) > MAX_ENCRYPTED_CHARS:
        logger.warning("mailbox: oversized message from %s dropped", sender_pubkey[:8])
        return
    if svc.friend_for_key(sender_pubkey) is None:
        # A key this master never accepted: an honest client deposits only
        # once the master holds its current key (chat_client._mailbox_deposit),
        # so this is a master that forgot the node, or a foreign client. Acked
        # all the same — the sender's outbox is the copy, delivered directly
        # once this master knows the key (SUPPORT-FIRST §1.4).
        logger.warning("mailbox: message %s from %s…, a key this master does not know, dropped",
                       message_uuid[:8], sender_pubkey[:16])
        return
    with get_conn() as conn:
        if not invite_tokens.friend_has_right(conn, sender_pubkey, "can_message"):
            logger.info("mailbox: message from %s without can_message dropped", sender_pubkey[:8])
            return
    try:
        result = svc.handle_incoming(sender_pubkey, encrypted, timestamp,
                                     message_uuid=message_uuid or None)
    except (ValueError, psycopg2.DataError, psycopg2.IntegrityError) as e:
        # The driver's and the server's words quote the value: its type alone
        logger.warning("mailbox: message %s from %s… cannot be kept (%s), dropped",
                       message_uuid[:8], sender_pubkey[:16], type(e).__name__)
        return
    if result is None:
        logger.info("mailbox: message %s from %s rejected", message_uuid[:8], sender_pubkey[:8])
    elif not result.get("duplicate"):
        ping_wake(sender_pubkey)


@chat_router.post("/key-rotation")
async def chat_key_rotation(request: Request):
    """A friend retired the key we know them by. MIRRORS
    desktop/p2p/sync_server.handle_chat_key_rotation: every field comes out
    of the signed notice, both the old key (continuity) and the new one
    (possession) must have signed it, and it is applied at once."""
    body = await _json_body(request)
    if body is None:
        return _err("invalid JSON", 400)
    return await in_chat_lane(_key_rotation, body)


def _key_rotation(body: dict) -> JSONResponse:
    import base64

    from desktop.node_identity import parse_rotation_notice

    svc = get_peer_chat()
    if svc is None:
        return _err("chat not available", 503)
    try:
        rotation_msg = base64.b64decode(body.get("rotation_message", ""))
        old_signature = bytes.fromhex(body.get("old_signature", ""))
        new_signature = bytes.fromhex(body.get("new_signature", ""))
    except (ValueError, TypeError):
        return _err("invalid JSON", 400)

    notice = parse_rotation_notice(rotation_msg, old_signature, new_signature)
    if notice is None:
        return _err("invalid signature", 403)
    friend = svc.get_friend_by_public_key(notice["old_public_key"])
    if friend is None:
        # Applied on an earlier delivery the sender never heard about — 200,
        # like the launcher's mirror, so it stops offering this link.
        if svc.get_friend_by_public_key(notice["new_public_key"]):
            return JSONResponse({"status": "accepted"})
        return _err("unknown sender", 404)
    svc.apply_key_rotation(friend["id"], notice["old_public_key"],
                           notice["new_public_key"], notice["new_invite_code"])
    logger.info("Key rotation applied for %s: %s… → %s…",
                friend.get("username", "?"), notice["old_public_key"][:16],
                notice["new_public_key"][:16])
    return JSONResponse({"status": "accepted"})


@chat_router.post("/history")
async def chat_history(request: Request):
    body = await _json_body(request)
    if body is None:
        return _err("invalid JSON", 400)
    return await in_chat_lane(_history, body,
                              "gzip" in request.headers.get("accept-encoding", ""))


def _history(body: dict, gzip_ok: bool) -> Response:
    svc = get_peer_chat()
    if svc is None:
        return _err("chat not available", 503)
    requester_pubkey = body.get("public_key_hex", "")
    signature_hex = body.get("signature", "")
    nonce = body.get("nonce", "")
    ts = body.get("ts")
    if not all(isinstance(v, str) for v in (requester_pubkey, signature_hex, nonce)):
        return _err("invalid JSON", 400)
    if not requester_pubkey:
        return _err("missing public_key_hex", 400)
    if not chat_wire.fresh(ts):
        return _err("stale timestamp", 403)
    ident = resolve_identity(settings)
    if not ident or not _verify_ed25519(
            requester_pubkey,
            chat_wire.history_payload(int(ts), nonce, ident["public_key_hex"]).decode("utf-8"),
            signature_hex):
        return _err("invalid signature", 403)

    friend = svc.friend_for_key(requester_pubkey)
    if not friend:
        return _err("not a friend", 403)
    if friend.get("is_blocked"):
        return _err("blocked", 403)
    with get_conn() as conn:
        if not invite_tokens.friend_has_right(conn, requester_pubkey,
                                              "can_message"):
            return _err("not permitted", 403)

    after = chat_wire.history_cursor(body.get("after"))
    with get_conn() as conn:
        rows = chat_wire.export_rows(conn, friend["id"], after)
        result_messages, out_ids, after, more = chat_wire.export_page(
            rows, lambda row: svc.seal_exported(row, requester_pubkey), after)
        if out_ids:
            # This node has no push loop: a page is how its messages arrive.
            chat_wire.mark_exported(conn, friend["id"], out_ids)

    logger.info("History export for %s: %d messages",
                friend.get("username", "?"), len(result_messages))
    page, encoding = wire.render({"messages": result_messages, "next": after, "more": more},
                                 gzip_ok)
    return Response(page, media_type="application/json",
                    headers={"Content-Encoding": encoding} if encoding else None)


# ---------------------------------------------------------------------------
# Relay protocol: wake stream + reachability probe
# ---------------------------------------------------------------------------

@relay_router.get("/wake-stream")
async def wake_stream(request: Request, pubkey: str = "", ts: str = "",
                      sig: str = "", invite: str = "",
                      voucher_until: str = "", voucher_sig: str = "",
                      instance: str = "", port: str = ""):
    svc = get_peer_chat()
    ident = resolve_identity(settings)
    if svc is None or not ident:
        return _err("relay not available", 503)
    if not valid_instance(instance):
        return _err("invalid instance", 400)
    # One spelling of a key: every table a stream touches is keyed by it,
    # and a refused key must not come back under its capitals.
    if not relay_admit.canonical_pubkey(pubkey):
        return _err("invalid pubkey", 400)
    if not chat_wire.fresh(ts):
        return _err("stale timestamp", 403)
    signed = f"wake_subscribe:{int(ts)}:{ident['public_key_hex']}:{pubkey}"
    if not _verify_ed25519(pubkey, signed, sig):
        return _err("invalid signature", 403)

    # Admission (Phase D). A presented voucher is ALWAYS processed —
    # friendship only waives its NECESSITY (master-path legacy): a
    # friend-client that wants to be announced still sends one. Gating on
    # friendship first silently dropped exactly that — two friendly
    # launchers could never relay for each other. Mirror of
    # desktop/p2p/sync_server.py.
    friend = await in_chat_lane(svc.friend_for_key, pubkey)
    if friend and friend.get("is_blocked"):
        return _err("not a friend", 403)
    voucher = None
    if invite and voucher_sig:
        from p2p_identity import verify_invite_code
        try:
            v_until = int(voucher_until)
        except ValueError:
            v_until = 0
        if v_until <= int(time.time()):
            return _err("voucher required", 403)
        if not verify_invite_code(invite, pubkey):
            return _err("invite does not match key", 403)
        if not _verify_ed25519(
                pubkey,
                voucher_payload(pubkey, ident["public_key_hex"], v_until),
                voucher_sig):
            return _err("invalid voucher", 403)
        # A voucher is a slot of this node's relaying: only while the switch
        # is on. Off, a friend's stream is its chat stream, with nothing
        # announced for it; a stranger has none.
        from routers.settings import _read
        relaying = await in_chat_lane(_read, "p2p.relay_enabled")
        if friend is None and not relaying:
            return _err("not relaying", 403)
        # A key refused here lately meets its refusal again — after the
        # signature, so nobody without the key learns of it or causes it,
        # and before room and the gate, which it spends nothing of. A
        # stranger's is the 409; a friend's voucher is not honoured and the
        # friend has its chat stream, said so, as with the switch off —
        # every node is the master's friend, and an older client has no
        # bare dial to fall back on.
        refused = admissions.refused(pubkey) if relaying else None
        if refused is not None and friend is None:
            return JSONResponse(refused, status_code=409,
                                headers={"Retry-After": str(refused["retry_after"])})
        if relaying and refused is None:
            held = _relay_clients.get(pubkey)
            if held is not None and held["invite_code"] != invite:
                # The invite this relay announces for the key is the one its
                # slot opened with: another spelling would be another DHT key.
                return _err("invite differs from the one announced here", 403)
            if held is None and not relay_has_room():
                return _err("relay full", 429)
            if friend is None:
                # A stranger's slot is for a verified identity — a
                # certificate and its proof, checked once by the identity
                # gate — never a bare key (mirror of desktop/p2p/sync_server
                # .handle_wake_stream). Room first: a full relay spends no
                # proof check.
                from desktop.p2p import peer_auth
                bundle = peer_auth.decode_cert_bundle(request.headers.get(peer_auth.HDR_CERT) or "")
                if bundle is None:
                    return _err("identity certificate required", 403)
                admission = await _identity_gate().admit(
                    pubkey, bundle["cert"], bundle["proof"],
                    request.client.host if request.client else None)
                if admission.status != "verified":
                    headers = ({"Retry-After": str(admission.retry_after)}
                               if admission.retry_after else None)
                    return JSONResponse({"error": admission.detail},
                                        status_code=admission.http_status, headers=headers)
            voucher = {"invite_code": invite, "until": v_until,
                       "signature": voucher_sig}
    elif not friend:
        return _err("voucher required", 403)
    mail_voucher = await _stream_mail_voucher(request, pubkey) if friend else None

    if voucher is not None:
        # Read again after the last wait: a refusal that landed meanwhile
        # ends this dial too, instead of a stream on a slot it ended.
        refused = admissions.refused(pubkey)
        if refused is not None and friend is None:
            return JSONResponse(refused, status_code=409,
                                headers={"Retry-After": str(refused["retry_after"])})
        if refused is not None:
            voucher = None
        elif pubkey not in _relay_clients and not relay_has_room():
            # Room too: strangers whose identities were checked side by side
            # each found it before the wait. No await from here to the slot.
            return _err("relay full", 429)
    # A friend's voucher not honoured (the switch off, or the key refused
    # here): its chat stream, said so — a client that came for a peer relay
    # lets this one go.
    unhonoured = bool(invite and voucher_sig) and voucher is None
    ip = request.client.host if request.client else "unknown"
    sub = _wake.register(pubkey, instance, ip)
    if sub is None:
        return _err("too many subscriptions", 429)
    if voucher is not None:
        with _relay_lock:
            _relay_clients[pubkey] = voucher
        _relay_clients_changed()
        if _client_announce_cb:
            try:
                _client_announce_cb(voucher["invite_code"], pubkey)
            except Exception as e:
                logger.warning("client announce failed: %s", e)
        admissions.opened(pubkey, ip, relay_admit.valid_port(port),
                          lambda frame: _wake.close(pubkey, frame))

    async def gen():
        try:
            yield ": connected\n\n"
            # Presence follows the friend row AS IT IS at bump time: the
            # UPDATE matches nothing for a voucher-only stranger, and a
            # friendship that appears while the stream is up starts
            # bumping at the next cycle, not at the next reconnect.
            await in_chat_lane(svc.update_friend_last_seen, pubkey)
            if _subscribe_hook is not None:
                try:
                    await _subscribe_hook(pubkey)
                except Exception as e:
                    logger.warning("subscribe hook failed for %s…: %s", pubkey[:8], e)
            cycles = 0
            while not sub.closed:
                try:
                    await asyncio.wait_for(sub.evt.wait(), timeout=15.0)
                    sub.evt.clear()
                    if sub.closed:
                        break
                    frames, envelopes, kinds = _wake.drain(sub)
                    for frame in frames:
                        yield "data: %s\n\n" % json.dumps(frame, ensure_ascii=False)
                    for envelope in envelopes:
                        yield "data: %s\n\n" % json.dumps(
                            {"type": "deliver", "envelope": envelope},
                            ensure_ascii=False)
                    for kind in kinds:
                        yield ('data: {"type": "wake", "kind": "%s"}\n\n'
                               % kind)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                cycles += 1
                if cycles >= 8:          # ~2 min — passive presence bump
                    await in_chat_lane(svc.update_friend_last_seen, pubkey)
                    cycles = 0
            if sub.last_frame is not None:
                yield "data: %s\n\n" % json.dumps(sub.last_frame, ensure_ascii=False)
        finally:
            # The announce lives exactly as long as the key holds a stream
            # here: a superseded stream, or one node of an account leaving
            # while another stays, must not withdraw it.
            if _wake.unregister(pubkey, instance, sub):
                with _relay_lock:
                    rec = _relay_clients.pop(pubkey, None)
                _relay_clients_changed()
                if rec:
                    admissions.closed(pubkey)
                if rec and _client_withdraw_cb:
                    try:
                        _client_withdraw_cb(rec["invite_code"], pubkey)
                    except Exception as e:
                        logger.warning("client withdraw failed: %s", e)

    headers = {RELAY_HEADER: "off"} if unhonoured else {}
    if mail_voucher:
        headers[chat_wire.MAIL_VOUCHER_HEADER] = chat_wire.encode_mail_voucher(mail_voucher)
    return EventStream(gen(), headers=headers or None)


async def _stream_mail_voucher(request: Request, pubkey: str) -> Optional[dict]:
    """The master's voucher on a friend's stream connect: its identity
    through the gate first when the gate has not verified it yet and the
    stream carries its certificate (a key new here since a rotation) — once,
    cached after. Mirrored by desktop/p2p/sync_server."""
    from desktop.p2p import master_node as role
    if not role.is_master():
        return None
    voucher = await in_chat_lane(_mail_voucher, pubkey)
    if voucher is None:
        from desktop.p2p import peer_auth
        bundle = peer_auth.decode_cert_bundle(request.headers.get(peer_auth.HDR_CERT) or "")
        if bundle is not None:
            admission = await _identity_gate().admit(
                pubkey, bundle["cert"], bundle["proof"],
                request.client.host if request.client else None)
            if admission.status == "verified":
                voucher = await in_chat_lane(_mail_voucher, pubkey)
    return voucher


@relay_router.get("/voucher")
async def relay_voucher(invite: str = "", pubkey: str = ""):
    """Prove our authority to relay for a client, asked by its invite (a
    sender) or its key (another relay's count, relay_admit) — mirrors
    desktop/p2p/sync_server.handle_relay_voucher. A black-hole impostor
    announcing someone else's invite has nothing to answer with here."""
    ident = resolve_identity(settings)
    with _relay_lock:
        for client, rec in _relay_clients.items():
            if (client == pubkey) if pubkey else (rec["invite_code"] == invite):
                answer = {
                    "client_pubkey": client,
                    "relay_pubkey": (ident or {}).get("public_key_hex", ""),
                    "until": rec["until"],
                    "signature": rec["signature"],
                }
                if not pubkey:
                    # Asked by key, the invite is not said: a key is known to
                    # every node it synced with, its invite names its user.
                    answer["invite_code"] = rec["invite_code"]
                return answer
    return _err("no such client", 404)


_probe_last: dict = {}         # pubkey -> monotonic seconds
_probe_lock = threading.Lock()
_own_addresses = frozenset     # () -> this node's own public addresses


def set_own_addresses(source) -> None:
    """Where the probe reads this node's own public addresses
    (chat_client.public_addresses) — main.py's, once it has a DHT."""
    global _own_addresses
    _own_addresses = source


@relay_router.post("/probe-connect")
async def probe_connect(request: Request):
    """Connectability check, BT-tracker style: connect BACK to the request's
    source address (never a caller-supplied IP — no reflector) on the port
    the caller claims to serve, and confirm the /health identity matches.
    A verdict exists only from an internet vantage: a source that is not
    globally routable gets `reachable: null` and spends no cooldown, and so
    does one behind this node's own router — known by its address, or by
    the call-back meeting this node's own key
    (mirrors desktop/p2p/sync_server.py)."""
    svc = get_peer_chat()
    ident = resolve_identity(settings)
    if svc is None or not ident:
        return _err("relay not available", 503)
    body = await _json_body(request)
    try:
        pubkey = body.get("public_key_hex", "")
        port = relay_admit.valid_port(body.get("port", 0))
        ts = body.get("ts")
        sig = body.get("signature", "")
    except AttributeError:
        return _err("invalid JSON", 400)
    if not isinstance(pubkey, str) or not pubkey or port is None:
        return _err("missing fields", 400)
    if not chat_wire.fresh(ts):
        return _err("stale timestamp", 403)
    signed = f"probe_request:{int(ts)}:{ident['public_key_hex']}:{port}"
    if not _verify_ed25519(pubkey, signed, sig):
        return _err("invalid signature", 403)
    friend = await in_chat_lane(svc.friend_for_key, pubkey)
    if not friend or friend.get("is_blocked"):
        return _err("not a friend", 403)

    source_ip = request.client.host if request.client else ""
    # No verdict from a source that is no internet vantage — a call-back
    # from here would test the LAN or, for a launcher on this very host,
    # this container's own loopback (measured 2026-09-08: `reachable:false`
    # for a node that was fine); without the trusted front every peer is the
    # bridge gateway here, so a front-less Docker master is never a vantage —
    # nor from one at our own public address. No cooldown spent: the
    # prober's try through our public address is the real one.
    unseen = relay_admit.no_vantage(source_ip, _own_addresses)
    if unseen is not None:
        return JSONResponse(relay_admit.probe_answer(unseen, source_ip, port))

    now = time.monotonic()
    with _probe_lock:
        last = _probe_last.get(pubkey, 0)
        if now - last < PROBE_COOLDOWN:
            return _err("probe cooldown", 429)
        _probe_last[pubkey] = now
        if len(_probe_last) > 10_000:     # bound the table under a flood
            for k in [k for k, v in _probe_last.items()
                      if now - v > PROBE_COOLDOWN]:
                _probe_last.pop(k, None)

    result = await relay_admit.call_back(source_ip, port, pubkey, ident["public_key_hex"])
    if result.same_router:
        # The call-back met this node itself: no probe was made of the
        # prober, so none is counted against it.
        with _probe_lock:
            if _probe_last.get(pubkey) == now:
                if last:
                    _probe_last[pubkey] = last
                else:
                    del _probe_last[pubkey]
    return JSONResponse(relay_admit.probe_answer(result, source_ip, port))


# ---------------------------------------------------------------------------
# Relay protocol: forwarding
#
# The relay is a pure forwarder — it stores NOTHING. A sender that cannot
# reach the recipient directly hands us the E2E envelope; we push it down
# the recipient's already-open wake stream and hold the sender's request
# until the recipient signs a receipt. No ack, no delivery: the message
# stays queued at the sender and is retried.
#
# The receipt is the recipient's Ed25519 signature over the message uuid
# and the ciphertext hash, so the SENDER verifies delivery — a relay cannot
# forge it, and a relay that fabricates an envelope gets no receipt because
# the forgery will not decrypt.
# ---------------------------------------------------------------------------

_pending_acks: dict = {}       # message_uuid -> (recipient_pubkey, sender_pubkey, Future)
_ack_lock = threading.Lock()


@relay_router.post("/forward")
async def relay_forward(request: Request):
    """Forward one envelope to a connected recipient and return their receipt."""
    svc = get_peer_chat()
    ident = resolve_identity(settings)
    if svc is None or not ident:
        return _err("relay not available", 503)
    body = await _json_body(request)
    try:
        sender = body.get("public_key_hex", "")
        recipient = body.get("to_public_key", "")
        envelope = body.get("envelope") or {}
        ts = body.get("ts")
        sig = body.get("signature", "")
        message_uuid = envelope.get("message_uuid", "")
        encrypted = envelope.get("encrypted", "")
    except AttributeError:
        return _err("invalid JSON", 400)
    if not all(isinstance(v, str) for v in (sender, recipient, sig, message_uuid, encrypted)):
        return _err("invalid JSON", 400)
    if not (sender and recipient and message_uuid and encrypted
            and envelope.get("timestamp")):
        return _err("missing fields", 400)
    if len(encrypted) > MAX_ENCRYPTED_CHARS:
        return _err("message too large", 413)
    if not chat_wire.fresh(ts):
        return _err("stale timestamp", 403)
    ct_hash = hashlib.sha256(encrypted.encode("utf-8")).hexdigest()
    signed = (f"relay_forward:{int(ts)}:{ident['public_key_hex']}"
              f":{message_uuid}:{ct_hash}")
    if not _verify_ed25519(sender, signed, sig):
        return _err("invalid signature", 403)
    # Admission (Phase D): a friend may forward to anyone subscribed here;
    # a STRANGER may forward only to a voucher-registered client — that is
    # the point of being someone's relay, and the client's E2E decrypt is
    # what actually rejects mail from non-friends.
    friend = await in_chat_lane(svc.friend_for_key, sender)
    if friend and friend.get("is_blocked"):
        return _err("not a friend", 403)
    if not friend:
        with _relay_lock:
            registered = recipient in _relay_clients
        if not registered:
            return _err("not a friend", 403)
    # The relay stamps the sender from the signature — a forwarded envelope
    # must never claim an authorship the signature does not back.
    envelope = dict(envelope, from_public_key=sender)

    loop = asyncio.get_running_loop()
    future = loop.create_future()
    with _ack_lock:
        inflight = sum(1 for _, s, _ in _pending_acks.values() if s == sender)
        if inflight >= FORWARD_INFLIGHT_PER_SENDER:
            return _err("too many forwards in flight", 429)
        _pending_acks[message_uuid] = (recipient, sender, future)
    try:
        # Every node of the recipient's account gets the envelope; the
        # first receipt answers.
        refused = _wake.queue_envelope(recipient, envelope)
        if refused == "not connected":
            # Tell the sender immediately rather than burning the timeout:
            # "not connected" is an answer, and it keeps the message queued.
            return _err("recipient not connected", 409)
        if refused:
            return _err("recipient busy", 429)
        try:
            ack = await asyncio.wait_for(future, timeout=FORWARD_ACK_TIMEOUT)
        except asyncio.TimeoutError:
            return JSONResponse({"delivered": False, "reason": "no ack"})
    finally:
        with _ack_lock:
            if _pending_acks.get(message_uuid, (None, None, None))[2] is future:
                del _pending_acks[message_uuid]

    logger.info("Relayed %s… from %s… to %s…", message_uuid[:8],
                sender[:8], recipient[:8])
    return JSONResponse({"delivered": True, "ack": ack})


@relay_router.post("/ack")
async def relay_ack(request: Request):
    """The recipient's signed receipt for a forwarded envelope."""
    svc = get_peer_chat()
    if svc is None:
        return _err("relay not available", 503)
    body = await _json_body(request)
    if body is None:
        return _err("invalid JSON", 400)
    pubkey = body.get("public_key_hex", "")
    message_uuid = body.get("message_uuid", "")
    ct_hash = body.get("ciphertext_sha256", "")
    sig = body.get("signature", "")
    if not all(isinstance(v, str) for v in (pubkey, message_uuid, ct_hash, sig)):
        return _err("invalid JSON", 400)
    if not (pubkey and message_uuid and ct_hash and sig):
        return _err("missing fields", 400)
    if not _verify_ed25519(pubkey, delivery_payload(message_uuid, ct_hash),
                           sig):
        return _err("invalid signature", 403)
    # A receipt may come from a friend OR a voucher-registered client
    # (Phase D) — the real gate is below: the uuid must match a pending
    # forward addressed to exactly this pubkey.
    friend = await in_chat_lane(svc.get_friend_by_public_key, pubkey)
    if friend and friend.get("is_blocked"):
        return _err("not a friend", 403)
    if not friend:
        with _relay_lock:
            registered = pubkey in _relay_clients
        if not registered:
            return _err("not a friend", 403)

    with _ack_lock:
        entry = _pending_acks.get(message_uuid)
        # The uuid must be one WE are waiting on, for THIS recipient — so a
        # receipt cannot be planted for someone else's forward.
        if entry is None or entry[0] != pubkey:
            return _err("no such forward", 404)
        future = entry[2]
    if not future.done():
        future.get_loop().call_soon_threadsafe(
            future.set_result,
            {"public_key_hex": pubkey, "message_uuid": message_uuid,
             "ciphertext_sha256": ct_hash, "signature": sig})
    return JSONResponse({"ok": True})
