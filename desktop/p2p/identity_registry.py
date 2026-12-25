"""Identity registry — every certified identity this node has met, and the
one-time proof verification behind identity-gated decisions.

`p2p_identities` is this node's LOCAL ledger of certified peers: the
certificate fields, `first_seen_at` (the anchor of witnessed age — a
hoarded certificate ripens in nobody's drawer), the last contact, and the
verification status of the proof-of-work. Its rows are never shared:
history is per-node, banlists are local (docs/design/P2P-SYNC-INTEGRITY.md
§§ "Proof-of-work certificates", "Defense strategy"). What leaves is a
verified identity's certificate and proof (no mining time), beside the
slices and sealed payloads it authored (slice_trust.author_certificate).

Verification is LAZY. Seeing an identity costs nothing but an upsert; the
~1.5 s Argon2id evaluation runs the first time the identity claims
something identity-gated (today: accepting an invite token that requires
a certificate; later: the identity lane, relay vouchers, preferred
sources). A stranger who never asks for anything is never verified — and
a flood of forged proofs is never evaluated unless its author invests in
coming back. `IdentityGate.admit` is that decision point: shape + authority
signature (µs) → ban list → registry rules → for `method: pow` one
evaluation under a process-wide semaphore of ONE (the 2 GiB working set
beside a resident ML stack is the real limit, not CPU) with an available-
memory guard, `HashingError` = "busy, retry", a per-address failure
backstop (a forged proof is a once-per-lifetime event for an honest peer,
so five failures an hour from one place is a WAF-grade signal). A proof
that verifies marks the identity `verified` for good; a proof that does not
is deterministic evidence: `failed` + `p2p_node_bans`. A proof another node
relays beside an author's catalogue slice is that node's word, not the
author's: it verifies the author, or its slice is dropped — never evidence,
never stored (`verify_relayed`).

Registry rules for a pubkey we already know: the authority anchor
`issued_at` must match (idempotent issuance — anything else is an anomaly
and the update is refused); `method` only ever moves pow → email (a device
holding a superseded pow certificate for an email identity is stale, not
suspicious); `email_token` may change (a changed mailbox); `first_seen_at`
survives every update, and a `verified` status every update but one: a
`pow` certificate signed anew, whose proof must be shown again — the work
was done over the earlier signature, which is the proof's challenge.

Succession (Ф13). A password change makes a new key; re-verifying the
mailbox makes the notary name the previous holder in the new certificate
(`predecessor`, cert v4), and the peppered `email_token` links every key
that ever verified that mailbox. On observe the new identity inherits from
its predecessor and its token-mates what this node WITNESSED about them:
`first_seen_at` (the older wins — witnessed age carries), the contact
count, and any ban (`p2p_node_bans` reason `succession`) — re-birth by
password change buys a verified user nothing, good or bad. Old rows get
`succeeded_by` = the current holder. Nothing is transferred that this node
did not see itself: a predecessor unknown here carries nothing.

Ripening (`T_min`) is a separate, computed property (`is_ripe`): the
identity lane will require it; token acceptance does not — a newborn
must be able to befriend the master minutes after birth, ripening buys
nothing on a social bit and would only delay every newcomer.

Shared by the launcher (aiohttp sync server) and the Docker peer surface
(FastAPI) through the bind mount — one implementation of "verified".
"""

import asyncio
import logging
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional

from desktop import machine_tier
from desktop.p2p import identity_pow, identity_proof

logger = logging.getLogger(__name__)

RIPENING_SECONDS = 3600            # T_min — see is_ripe()
IDENTITY_ROWS_CAP = 50_000         # state-growth cap: oldest unverified evicted
BAN_ROWS_CAP = 10_000              # pow_failed rows kept (keys are free)
FAILS_PER_ADDR_HOUR = 5
VERIFY_WAIT_SECONDS = 20.0         # queue wait before answering "busy"
RETRY_BUSY_SECONDS = 30
RETRY_RATE_LIMITED_SECONDS = 3600

SCHEMA_SQL = (
    """DO $$ BEGIN
         CREATE TYPE p2p_cert_method AS ENUM ('pow', 'email');
       EXCEPTION WHEN duplicate_object THEN NULL; END $$""",
    """DO $$ BEGIN
         CREATE TYPE p2p_email_class AS ENUM ('major', 'other', 'disposable');
       EXCEPTION WHEN duplicate_object THEN NULL; END $$""",
    """DO $$ BEGIN
         CREATE TYPE p2p_identity_status AS ENUM ('unverified', 'verified', 'failed');
       EXCEPTION WHEN duplicate_object THEN NULL; END $$""",
    """CREATE TABLE IF NOT EXISTS p2p_identities (
         pubkey          TEXT PRIMARY KEY,
         cert_v          SMALLINT NOT NULL,
         method          p2p_cert_method NOT NULL,
         issued_at       TIMESTAMPTZ NOT NULL,
         difficulty      BIGINT NOT NULL,
         params_version  SMALLINT NOT NULL,
         email_token     TEXT,
         email_class     p2p_email_class,
         email_domain_token TEXT,
         issuer          TEXT NOT NULL,
         cert_sig        TEXT NOT NULL,
         proof_nonce     TEXT,
         status          p2p_identity_status NOT NULL DEFAULT 'unverified',
         fail_reason     TEXT,
         first_seen_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
         verified_at     TIMESTAMPTZ,
         last_seen_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
         contacts        BIGINT NOT NULL DEFAULT 1,
         first_addr      UUID,
         last_addr       UUID,
         predecessor     TEXT,
         succeeded_by    TEXT,
         first_subnet    UUID,
         last_subnet     UUID
       )""",
    """ALTER TABLE p2p_identities ADD COLUMN IF NOT EXISTS email_domain_token TEXT""",
    """ALTER TABLE p2p_identities ADD COLUMN IF NOT EXISTS predecessor TEXT""",
    """ALTER TABLE p2p_identities ADD COLUMN IF NOT EXISTS succeeded_by TEXT""",
    """ALTER TABLE p2p_identities ADD COLUMN IF NOT EXISTS first_subnet UUID""",
    """ALTER TABLE p2p_identities ADD COLUMN IF NOT EXISTS last_subnet UUID""",
    """CREATE INDEX IF NOT EXISTS idx_p2p_identities_first_addr
         ON p2p_identities (first_addr) WHERE first_addr IS NOT NULL""",
    """CREATE INDEX IF NOT EXISTS idx_p2p_identities_last_addr
         ON p2p_identities (last_addr) WHERE last_addr IS NOT NULL""",
    """CREATE INDEX IF NOT EXISTS idx_p2p_identities_first_subnet
         ON p2p_identities (first_subnet) WHERE first_subnet IS NOT NULL""",
    """CREATE INDEX IF NOT EXISTS idx_p2p_identities_last_subnet
         ON p2p_identities (last_subnet) WHERE last_subnet IS NOT NULL""",
    """CREATE INDEX IF NOT EXISTS idx_p2p_identities_email_token
         ON p2p_identities (email_token) WHERE email_token IS NOT NULL""",
    """CREATE INDEX IF NOT EXISTS idx_p2p_identities_email_domain
         ON p2p_identities (email_domain_token) WHERE email_domain_token IS NOT NULL""",
    """CREATE INDEX IF NOT EXISTS idx_p2p_identities_last_seen
         ON p2p_identities (last_seen_at)""",
    """CREATE INDEX IF NOT EXISTS idx_p2p_identities_issued
         ON p2p_identities (issued_at)""",
)


def ensure_schema(conn) -> None:
    """Idempotent DDL — a node updated in place gains the registry without a
    manual migration (desktop/migrations/001_initial.sql carries the same)."""
    with conn.cursor() as cur:
        for stmt in SCHEMA_SQL:
            cur.execute(stmt)
    conn.commit()


def parse_issued_at(iso: str) -> datetime:
    return datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def is_ripe(cert: dict, now: Optional[datetime] = None) -> bool:
    now = now or datetime.now(timezone.utc)
    return (now - parse_issued_at(cert["issued_at"])).total_seconds() >= RIPENING_SECONDS


def addr_uuid(host: Optional[str]) -> Optional[str]:
    if not host:
        return None
    from desktop.p2p.mb_slice_queries import addr_uuid as _addr_uuid
    return _addr_uuid(host)


def subnet_uuid(host: Optional[str]) -> Optional[str]:
    """The /24 (IPv6 /48) sibling of addr_uuid — the subnet axis of
    similarity (contact_log.addr_ids is the same formula)."""
    from desktop.p2p.contact_log import addr_ids
    return addr_ids(host)[1]


_ROW_COLUMNS = ("pubkey", "cert_v", "method", "issued_at", "difficulty",
                "params_version", "email_token", "email_class", "email_domain_token", "issuer",
                "cert_sig", "proof_nonce", "status", "fail_reason",
                "first_seen_at", "verified_at", "last_seen_at", "contacts",
                "first_addr", "last_addr", "predecessor", "succeeded_by",
                "first_subnet", "last_subnet")


def get(conn, pubkey: str) -> Optional[dict]:
    with conn.cursor() as cur:
        cur.execute(f"SELECT {', '.join(_ROW_COLUMNS)} FROM p2p_identities WHERE pubkey = %s",
                    (pubkey.lower(),))
        row = cur.fetchone()
    return dict(zip(_ROW_COLUMNS, row)) if row else None


def touch(conn, pubkey: str, addr: Optional[str] = None) -> Optional[dict]:
    """A signed request from an already-known identity: bump the contact
    counters, return the row (None when the identity never introduced
    itself here — the caller answers `X-Sautium-Peer-Identity: unknown`)."""
    with conn.cursor() as cur:
        cur.execute("""
            UPDATE p2p_identities
               SET last_seen_at = now(), contacts = contacts + 1,
                   last_addr = COALESCE(%s, last_addr),
                   last_subnet = COALESCE(%s, last_subnet)
             WHERE pubkey = %s
        """, (addr_uuid(addr), subnet_uuid(addr), pubkey.lower()))
        hit = cur.rowcount
    conn.commit()
    return get(conn, pubkey) if hit else None


def lane_for(row: Optional[dict], signed: bool = True,
             now: Optional[datetime] = None) -> str:
    """anonymous | stranger | identity — a signed request is a stranger
    until its identity is verified AND ripe (standing joins the condition
    later); an unsigned one is anonymous whatever the registry knows."""
    from desktop.p2p.peer_auth import LANE_ANONYMOUS, LANE_IDENTITY, LANE_STRANGER
    if not signed:
        return LANE_ANONYMOUS
    if row is None:
        return LANE_STRANGER
    now = now or datetime.now(timezone.utc)
    ripe = (now - row["issued_at"]).total_seconds() >= RIPENING_SECONDS
    return LANE_IDENTITY if row["status"] == "verified" and ripe else LANE_STRANGER


def is_banned(conn, pubkey: str) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM p2p_node_bans WHERE pubkey = %s LIMIT 1", (pubkey.lower(),))
        return cur.fetchone() is not None


# A key refused here on every lane, as the peer middlewares refuse it: a ban
# row, or a proof that failed here — the status stays when its ban row is
# evicted past BAN_ROWS_CAP. `{key}` is the SQL of a lower-case key.
REFUSED_SQL = """(EXISTS (SELECT 1 FROM p2p_node_bans WHERE pubkey = {key})
                  OR EXISTS (SELECT 1 FROM p2p_identities
                              WHERE pubkey = {key} AND status = 'failed'))"""


# Whom the master vouchers for at its Worker mailbox (SUPPORT-FIRST §2.3): a
# friend it takes mail from — not blocked, with `can_message`
# (invite_tokens.friend_has_right's rule) — whose identity this gate verified
# and that no ban holds. Both peer surfaces ask it.
_MAIL_VOUCHER_SQL = """
    SELECT EXISTS (
        SELECT 1 FROM friends f
         WHERE lower(f.public_key_hex) = %(k)s AND NOT f.is_blocked
           AND (f.source != 'token'
                OR EXISTS (SELECT 1 FROM friend_rights fr
                            WHERE fr.friend_id = f.id AND fr.p2p_right = 'can_message'))
           AND EXISTS (SELECT 1 FROM p2p_identities i
                        WHERE i.pubkey = %(k)s AND i.status = 'verified')
           AND NOT EXISTS (SELECT 1 FROM p2p_node_bans b WHERE b.pubkey = %(k)s))"""


def takes_mail_voucher(conn, pubkey: str) -> bool:
    with conn.cursor() as cur:
        cur.execute(_MAIL_VOUCHER_SQL, {"k": pubkey.lower()})
        return bool(cur.fetchone()[0])


def refused(conn, pubkey: str) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT " + REFUSED_SQL.format(key="%(k)s"), {"k": pubkey.lower()})
        return bool(cur.fetchone()[0])


def observe(conn, cert: dict, *, proof: Optional[dict] = None,
            addr: Optional[str] = None) -> dict:
    """Upsert a certified identity under the registry rules (module doc).
    `cert` must already be authority-verified by the caller. Returns the
    row after the update; `row['anomaly']` is True when the update was
    refused because the authority anchor changed."""
    pubkey = cert["pubkey"].lower()
    issued_at = parse_issued_at(cert["issued_at"])
    addr_id = addr_uuid(addr)
    subnet_id = subnet_uuid(addr)
    proof_nonce = proof["nonce"] if identity_proof.proof_binds(proof, cert) else None
    email_status = "verified" if cert["method"] == "email" else "unverified"
    # A pow certificate's email fields are empty, as "" or as null alike (the
    # signed payload reads both as ""): stored as NULL, never as an enum value.
    token, klass, domain, predecessor = (cert.get(f) or None for f in (
        "email_token", "email_class", "email_domain_token", "predecessor"))
    existing = get(conn, pubkey)
    with conn.cursor() as cur:
        if existing is None:
            cur.execute("""
                INSERT INTO p2p_identities (pubkey, cert_v, method, issued_at, difficulty,
                    params_version, email_token, email_class, email_domain_token, issuer,
                    cert_sig, proof_nonce, status, verified_at, first_addr, last_addr, predecessor,
                    first_subnet, last_subnet)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        CASE WHEN %s = 'verified' THEN now() END, %s, %s, %s, %s, %s)
            """, (pubkey, cert["v"], cert["method"], issued_at, cert["difficulty"],
                  cert["params_version"], token, klass, domain, cert["issuer"], cert["sig"],
                  proof_nonce, email_status, email_status, addr_id, addr_id, predecessor,
                  subnet_id, subnet_id))
            _evict_if_over_cap(cur)
            _succeed(cur, pubkey, cert)
            conn.commit()
            row = get(conn, pubkey)
            row["anomaly"] = False
            return row

        if existing["issued_at"] != issued_at:
            logger.warning("identity %s presented a certificate with a different issued_at "
                           "(%s vs known %s) — refusing the update",
                           pubkey[:8], cert["issued_at"], existing["issued_at"].isoformat())
            existing["anomaly"] = True
            return existing

        stale = existing["method"] == "email" and cert["method"] == "pow"
        if stale:
            cur.execute("""
                UPDATE p2p_identities
                   SET last_seen_at = now(), contacts = contacts + 1,
                       last_addr = COALESCE(%s, last_addr),
                       last_subnet = COALESCE(%s, last_subnet)
                 WHERE pubkey = %s
            """, (addr_id, subnet_id, pubkey))
        else:
            upgrade = existing["method"] == "pow" and cert["method"] == "email"
            # A pow proof is work over the certificate's signature (its
            # challenge), so a pow certificate signed anew is unproven: the
            # nonce proved for the earlier one would fail beside it. Compared
            # as bytes — the registry keeps whichever spelling it last saw.
            reproved = (existing["method"] == "pow" and cert["method"] == "pow"
                        and bytes.fromhex(existing["cert_sig"]) != bytes.fromhex(cert["sig"]))
            cur.execute("""
                UPDATE p2p_identities
                   SET cert_v = %(v)s, method = %(method)s, difficulty = %(difficulty)s,
                       params_version = %(params)s, email_token = %(token)s,
                       email_class = %(klass)s, email_domain_token = %(domain)s,
                       issuer = %(issuer)s, cert_sig = %(sig)s,
                       predecessor = COALESCE(%(predecessor)s, predecessor),
                       -- the nonce a verification proved stays while its certificate does
                       proof_nonce = CASE WHEN %(reproved)s THEN %(nonce)s
                                          WHEN status = 'verified' THEN proof_nonce
                                          ELSE COALESCE(%(nonce)s, proof_nonce) END,
                       status = CASE WHEN status = 'failed' THEN status
                                     WHEN %(upgrade)s THEN 'verified'::p2p_identity_status
                                     WHEN %(reproved)s THEN 'unverified'::p2p_identity_status
                                     ELSE status END,
                       verified_at = CASE WHEN status = 'failed' THEN verified_at
                                          WHEN %(upgrade)s THEN COALESCE(verified_at, now())
                                          WHEN %(reproved)s THEN NULL
                                          ELSE verified_at END,
                       last_seen_at = now(), contacts = contacts + 1,
                       last_addr = COALESCE(%(addr)s, last_addr),
                       last_subnet = COALESCE(%(subnet)s, last_subnet)
                 WHERE pubkey = %(pubkey)s
            """, {"v": cert["v"], "method": cert["method"], "difficulty": cert["difficulty"],
                  "params": cert["params_version"], "token": token, "klass": klass,
                  "domain": domain, "issuer": cert["issuer"], "sig": cert["sig"],
                  "predecessor": predecessor, "reproved": reproved, "nonce": proof_nonce,
                  "upgrade": upgrade, "addr": addr_id, "subnet": subnet_id, "pubkey": pubkey})
            if reproved and existing["status"] != "failed":
                logger.info("identity %s presented a pow certificate signed anew — its proof "
                            "is asked again", pubkey[:8])
            _succeed(cur, pubkey, cert)
    conn.commit()
    row = get(conn, pubkey)
    row["anomaly"] = False
    return row


def _succeed(cur, pubkey: str, cert: dict) -> None:
    """Carry what this node witnessed about the identity's predecessors onto
    the new key: the notary-named predecessor and every row sharing the
    email token (the hard link), excluding the key itself. Idempotent — a
    row already pointing at this holder contributes nothing twice."""
    predecessor = (cert.get("predecessor") or "").lower() or None
    token = cert.get("email_token") if cert.get("method") == "email" else None
    if not predecessor and not token:
        return
    cur.execute("""
        SELECT pubkey, first_seen_at, contacts, status, succeeded_by,
               EXISTS (SELECT 1 FROM p2p_node_bans b WHERE b.pubkey = i.pubkey) AS banned
          FROM p2p_identities i
         WHERE pubkey <> %s AND (pubkey = %s OR (%s IS NOT NULL AND email_token = %s))
    """, (pubkey, predecessor, token, token))
    linked = cur.fetchall()
    if not linked:
        return
    fresh = [r for r in linked if r[4] != pubkey]
    first_seen = min(r[1] for r in linked)
    carried = max((r[2] for r in fresh), default=0)
    cur.execute("""
        UPDATE p2p_identities
           SET first_seen_at = LEAST(first_seen_at, %s), contacts = contacts + %s, succeeded_by = NULL
         WHERE pubkey = %s
    """, (first_seen, carried, pubkey))
    cur.execute("UPDATE p2p_identities SET succeeded_by = %s WHERE pubkey = ANY(%s)",
                (pubkey, [r[0] for r in linked]))
    inherited_ban = [r[0] for r in linked if r[3] == "failed" or r[5]]
    if inherited_ban:
        cur.execute("SELECT 1 FROM p2p_node_bans WHERE pubkey = %s LIMIT 1", (pubkey,))
        if cur.fetchone() is None:
            _ban(cur, pubkey, None, "succession")
            logger.info("identity %s inherits a ban from %s", pubkey[:8],
                        ", ".join(p[:8] for p in inherited_ban))
    if fresh:
        logger.info("identity %s succeeds %s (witnessed age carried)", pubkey[:8],
                    ", ".join(r[0][:8] for r in fresh))


def _evict_if_over_cap(cur) -> None:
    cur.execute("SELECT count(*) FROM p2p_identities")
    if cur.fetchone()[0] <= IDENTITY_ROWS_CAP:
        return
    cur.execute("""
        DELETE FROM p2p_identities WHERE pubkey IN (
            SELECT pubkey FROM p2p_identities WHERE status = 'unverified'
             ORDER BY last_seen_at ASC LIMIT 1000)
    """)


def mark_verified(conn, pubkey: str, proof_nonce: str) -> None:
    with conn.cursor() as cur:
        cur.execute("""
            UPDATE p2p_identities
               SET status = 'verified', verified_at = COALESCE(verified_at, now()),
                   proof_nonce = %s, fail_reason = NULL
             WHERE pubkey = %s
        """, (proof_nonce, pubkey.lower()))
    conn.commit()


def mark_failed(conn, pubkey: str, addr: Optional[str], reason: str) -> None:
    """Deterministic evidence: the identity is `failed` here and its pubkey
    goes on the local ban list (never shared)."""
    with conn.cursor() as cur:
        _ban(cur, pubkey.lower(), addr, reason)
    conn.commit()


def _ban(cur, pubkey: str, addr: Optional[str], reason: str) -> None:
    cur.execute("""
        UPDATE p2p_identities SET status = 'failed', fail_reason = %s
         WHERE pubkey = %s
    """, (reason, pubkey))
    cur.execute("""
        INSERT INTO p2p_node_bans (pubkey, addr, reason) VALUES (%s, %s, %s)
    """, (pubkey, addr_uuid(addr), reason))
    cur.execute("SELECT count(*) FROM p2p_node_bans WHERE reason = %s", (reason,))
    if cur.fetchone()[0] > BAN_ROWS_CAP:
        cur.execute("""
            DELETE FROM p2p_node_bans WHERE id IN (
                SELECT id FROM p2p_node_bans WHERE reason = %s
                 ORDER BY created_at ASC LIMIT 500)
        """, (reason,))


# One memory-hard evaluation at a time in a process, whichever path asks for
# it: the async gate below (identity-gated requests) and `verify_relayed` (an
# author of catalogue slices, on a thread of the slice cycle). Two at once
# would hold 4 GiB beside a resident ML stack. Taken without waiting on
# either path, so no thread is ever parked on it.
_EVALUATION = threading.Semaphore(1)

# Relayed proofs that did not verify, by (key, certificate signature, nonce):
# evaluated once in a process, however often a node forwards them again — a
# nonce beside another certificate of the key is another proof.
_REJECTED: set = set()
_REJECTED_MAX = 4096
# When relayed proofs failed in the last day, by the key of the node that
# brought them and by the author they claimed: at most _RELAYED_PER_DAY failed
# nonces are evaluated a day from one relay, whatever authors it names, and of
# one author from relays other than itself — a node that sends fifty fake
# proofs costs three 2 GiB evaluations, never fifty. The author's own
# presentation (it passed its slice on itself) is evaluated whatever others
# brought for it: anyone can serve an honest author's slices beside a false
# nonce, and that must not keep the author's true proof from verifying.
_RELAYED_FAILED: Dict[str, List[float]] = {}
_RELAY_FAILED: Dict[str, List[float]] = {}
_RELAYED_LOCK = threading.Lock()       # the slice cycles of both families, click-to-mint
_RELAYED_PER_DAY = 3
_RELAYED_DAY_S = 86400.0


def _failed_today(failed: Dict[str, List[float]], key: str, now: float) -> List[float]:
    return [t for t in failed.get(key, ()) if now - t < _RELAYED_DAY_S]


def _note_failed(failed: Dict[str, List[float]], key: str, recent: List[float], now: float) -> None:
    """Under _RELAYED_LOCK. At the cap the days that are over go first, then
    the key with the fewest failures today, the oldest of them: relay keys
    cost nothing, so wiping a key at its bound would take as many evaluations
    for every key the table holds."""
    if key not in failed and len(failed) >= _REJECTED_MAX:
        for k in [k for k, ts in failed.items() if not ts or now - ts[-1] >= _RELAYED_DAY_S]:
            del failed[k]
        if len(failed) >= _REJECTED_MAX:
            del failed[min(failed, key=lambda k: (len(_failed_today(failed, k, now)), failed[k][-1]))]
    failed[key] = recent + [now]


def verify_relayed(conn, cert: dict, proof: Optional[dict], relay: str) -> str:
    """A `pow` author's proof that came with one of its slices from `relay`,
    the key the node's channel proved (empty where no channel proved one) —
    that node's word, and the author's own only where `relay` is the author.
    Evaluated on this thread when the node can afford it now (the load meter
    at its ceiling, another evaluation running or too little memory leave it
    'unverified' for a later try, where the identity gate's `admit` answers
    busy; a policy version this build does not know leaves it 'unverified'
    too, counted against no one); a proof that
    verifies is kept as the author's own verification keeps it ('verified');
    one that does not is no evidence against the author — nothing is
    recorded, the slice carrying it is dropped ('failed'), and that nonce
    beside that certificate is never evaluated again. After _RELAYED_PER_DAY
    failed nonces in a day brought by `relay`, none it brings is evaluated
    that day, and after as many of the author's, none of the author's that
    another node brings ('unverified': kept, not passed on). Never called for
    a verified author."""
    if not identity_proof.proof_binds(proof, cert):
        return "unverified"
    if cert.get("params_version") not in identity_pow.POW_PARAMS:
        # A policy this build does not know: no evaluation could tell, and a
        # refusal would count against an honest relay.
        return "unverified"
    author, relay = cert["pubkey"].lower(), (relay or "").lower()
    seen = (author, "".join(str(cert.get("sig") or "").split()).lower(), proof["nonce"])
    # Only a key a channel proved can be the author's own presentation.
    own = bool(relay) and relay == author
    with _RELAYED_LOCK:
        if seen in _REJECTED:
            return "failed"
        now = time.monotonic()
        by_relay = _failed_today(_RELAY_FAILED, relay, now)
        of_author = _failed_today(_RELAYED_FAILED, author, now)
    if len(by_relay) >= _RELAYED_PER_DAY or (not own and len(of_author) >= _RELAYED_PER_DAY):
        return "unverified"
    from desktop.p2p import load_meter
    meter = load_meter.current()
    if meter is not None and meter.headroom < load_meter.VERIFY_MIN_HEADROOM:
        return "unverified"
    if not _EVALUATION.acquire(blocking=False):
        return "unverified"
    try:
        avail = identity_pow.mem_available_kib()
        if avail is not None and avail < identity_proof.MEM_GUARD_KIB:
            return "unverified"
        try:
            ok = identity_proof.verify_proof(proof, cert)
        except identity_pow.HashingError:
            return "unverified"
    finally:
        _EVALUATION.release()
    if ok:
        mark_verified(conn, author, proof["nonce"])
        return "verified"
    with _RELAYED_LOCK:
        if len(_REJECTED) >= _REJECTED_MAX:
            _REJECTED.clear()
        _REJECTED.add(seen)
        now = time.monotonic()
        _note_failed(_RELAY_FAILED, relay, _failed_today(_RELAY_FAILED, relay, now), now)
        _note_failed(_RELAYED_FAILED, author, _failed_today(_RELAYED_FAILED, author, now), now)
    logger.warning("a proof of identity %s relayed by %s did not verify — its slice dropped",
                   author[:8], relay[:8] or "-")
    return "failed"


# A node too small to check a proof-of-work identity says so; one verified
# by email it knows at once, by the certificate's signature. The guest's
# client parks on this answer until its own identity changes (chat_client).
UNVERIFIABLE = "identity proof cannot be checked on this node"


@dataclass(frozen=True)
class Admission:
    status: str                    # verified | invalid | proof_required | unverifiable | failed | banned | busy | rate_limited
    detail: str = ""
    retry_after: Optional[int] = None

    @property
    def http_status(self) -> int:
        return {"verified": 200, "busy": 503, "rate_limited": 429}.get(self.status, 403)


class IdentityGate:
    """The identity-gated admission of one process (module doc)."""

    def __init__(self, conn_factory: Callable, verify_certificate: Callable[[dict], bool], *,
                 in_thread: Callable = asyncio.to_thread,
                 mem_available_kib: Callable[[], Optional[int]] = identity_pow.mem_available_kib,
                 mem_limit_kib: Callable[[], Optional[int]] = machine_tier.memory_limit_kib,
                 mem_guard_kib: int = identity_proof.MEM_GUARD_KIB):
        """`conn_factory()` returns a context manager yielding a psycopg2
        connection, asked for where `in_thread` runs what it is given;
        `verify_certificate` is the surface's authority mirror."""
        self._conn_factory = conn_factory
        self._in_thread = in_thread
        self._verify_certificate = verify_certificate
        self._mem_available_kib = mem_available_kib
        self._mem_guard_kib = mem_guard_kib
        # A machine whose whole memory is under the guard can never run an
        # evaluation: decided once, from the machine. Its answer to a
        # proof-of-work identity is a stated refusal (UNVERIFIABLE) — "busy,
        # come back in 30 s" for ever was a retry loop on the guest and a
        # silence for its person (PI-NODE-2B §3.2).
        limit = mem_limit_kib()
        self.can_evaluate = limit is None or limit >= mem_guard_kib
        # Requests waiting for the evaluator wait on the event loop, holding
        # no thread; one that is cancelled holds nothing.
        self._queue = asyncio.Semaphore(1)
        self._fails: dict = {}
        self._fails_lock = threading.Lock()

    def _addr_rate_limited(self, addr: Optional[str]) -> bool:
        if not addr:
            return False
        now = time.time()
        with self._fails_lock:
            stamps = [t for t in self._fails.get(addr, ()) if now - t < 3600]
            self._fails[addr] = stamps
            return len(stamps) >= FAILS_PER_ADDR_HOUR

    def _note_failure(self, addr: Optional[str]) -> None:
        if not addr:
            return
        with self._fails_lock:
            self._fails.setdefault(addr, []).append(time.time())
            if len(self._fails) > 10_000:
                self._fails = {a: s for a, s in self._fails.items() if s and time.time() - s[-1] < 3600}

    def _db(self, fn):
        with self._conn_factory() as conn:
            return fn(conn)

    async def admit(self, pubkey: str, cert: dict, proof: Optional[dict],
                    addr: Optional[str]) -> Admission:
        pubkey = pubkey.lower()
        if not cert:
            # Absent is not invalid: said apart, a guest's log tells which
            return Admission("invalid", "identity certificate required")
        if not (isinstance(cert, dict) and self._verify_certificate(cert)
                and cert.get("pubkey", "").lower() == pubkey):
            return Admission("invalid", "identity certificate invalid")

        def _observe(conn):
            if is_banned(conn, pubkey):
                return None
            return observe(conn, cert, proof=proof, addr=addr)

        row = await self._in_thread(self._db, _observe)
        if row is None:
            return Admission("banned", "identity banned")
        if row["anomaly"]:
            return Admission("invalid", "certificate anchor mismatch")
        if row["status"] == "failed":
            return Admission("failed", "identity proof previously failed")
        if row["status"] == "verified":
            return Admission("verified")

        # method: pow, not yet verified — the one-time evaluation, where
        # this machine can ever run one (said before the proof is asked for:
        # a proof presented here would change nothing)
        if not self.can_evaluate:
            return Admission("unverifiable", UNVERIFIABLE)
        if not identity_proof.proof_binds(proof, cert):
            return Admission("proof_required", "identity proof required")
        if self._addr_rate_limited(addr):
            return Admission("rate_limited", "too many failed proofs from this address",
                             RETRY_RATE_LIMITED_SECONDS)
        from desktop.p2p import load_meter
        meter = load_meter.current()
        if meter is not None and meter.headroom < load_meter.VERIFY_MIN_HEADROOM:
            return Admission("busy", "node at its ceiling", RETRY_BUSY_SECONDS)   # the ceiling wins
        try:
            await asyncio.wait_for(self._queue.acquire(), VERIFY_WAIT_SECONDS)
        except asyncio.TimeoutError:
            return Admission("busy", "verifier busy", RETRY_BUSY_SECONDS)
        try:
            # The process-wide permit is shared with the slice cycle's thread
            # (verify_relayed), which never waits for it either.
            if not _EVALUATION.acquire(blocking=False):
                return Admission("busy", "verifier busy", RETRY_BUSY_SECONDS)
            try:
                avail = self._mem_available_kib()
                if avail is not None and avail < self._mem_guard_kib:
                    return Admission("busy", "verifier short of memory", RETRY_BUSY_SECONDS)
                try:
                    ok = await asyncio.to_thread(identity_proof.verify_proof, proof, cert)
                except identity_pow.HashingError:
                    return Admission("busy", "verifier could not allocate", RETRY_BUSY_SECONDS)
            finally:
                _EVALUATION.release()
        finally:
            self._queue.release()

        if ok:
            await self._in_thread(self._db, lambda c: mark_verified(c, pubkey, proof["nonce"]))
            logger.info("identity %s verified (E=%s)", pubkey[:8], cert["difficulty"])
            return Admission("verified")
        await self._in_thread(self._db, lambda c: mark_failed(c, pubkey, addr, "pow_failed"))
        self._note_failure(addr)
        logger.warning("identity %s presented an invalid proof — banned", pubkey[:8])
        return Admission("failed", "identity proof invalid")


@contextmanager
def psycopg2_conn_factory(dsn: str):
    """A conn_factory for surfaces without a pool (the launcher): one
    short-lived autocommit connection per call."""
    import psycopg2
    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    try:
        yield conn
    finally:
        conn.close()


# ----------------------------------------------------------------------------
# python -m desktop.p2p.identity_registry --selftest --dsn postgresql://...
# ----------------------------------------------------------------------------

def _selftest(dsn: str) -> None:
    """End-to-end against a REAL database (throwaway keys, cleaned up):
    schema, observe rules, admit paths incl. a real 2 GiB verification."""
    import os
    from functools import partial
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from desktop.p2p import birth_cert

    authority = Ed25519PrivateKey.generate()
    issuer = authority.public_key().public_bytes_raw().hex()
    trusted_verify = partial(birth_cert.verify_certificate, trusted=[issuer])

    def make_cert(method="pow", difficulty=2, issued_at="2026-08-17T10:00:00Z", pubkey=None):
        cert = {"v": 4, "pubkey": pubkey or os.urandom(32).hex(), "issued_at": issued_at,
                "method": method, "difficulty": difficulty, "params_version": 1,
                "email_token": os.urandom(32).hex() if method == "email" else None,
                "email_class": "other" if method == "email" else None,
                "email_domain_token": "cd" * 32 if method == "email" else None,
                "predecessor": None, "issuer": issuer}
        cert["sig"] = authority.sign(birth_cert.canonical_payload(cert)).hex()
        return cert

    factory = partial(psycopg2_conn_factory, dsn)
    with factory() as conn:
        ensure_schema(conn)
    gate = IdentityGate(factory, trusted_verify)
    created = []

    async def run():
        # email identity: verified on sight
        e = make_cert("email"); created.append(e["pubkey"])
        assert (await gate.admit(e["pubkey"], e, None, "203.0.113.5")).status == "verified"
        # pow without proof → proof_required, row unverified
        p = make_cert("pow"); created.append(p["pubkey"])
        assert (await gate.admit(p["pubkey"], p, None, "203.0.113.6")).status == "proof_required"
        with factory() as conn:
            assert get(conn, p["pubkey"])["status"] == "unverified"
        # real proof at 2 GiB, E=2 → verified (one evaluation on admit)
        nonce = identity_pow.pow_mine(identity_pow.pow_challenge(p), p["difficulty"],
                                      identity_pow.POW_PARAMS[1])
        proof = identity_proof.make_proof(p, nonce)
        # at the ceiling the 2 GiB evaluation is not attempted (503, nothing recorded)
        from desktop.p2p import load_meter
        class Ceiling:
            headroom = 0.05
        prev_meter = load_meter.current()
        load_meter.install(Ceiling())
        try:
            busy = await gate.admit(p["pubkey"], p, proof, "203.0.113.6")
            assert busy.status == "busy" and busy.http_status == 503, busy
        finally:
            load_meter._current = prev_meter
        with factory() as conn:
            assert get(conn, p["pubkey"])["status"] == "unverified"
        t0 = time.perf_counter()
        assert (await gate.admit(p["pubkey"], p, proof, "203.0.113.6")).status == "verified"
        print(f"  verified real proof in {time.perf_counter() - t0:.2f}s")
        assert (await gate.admit(p["pubkey"], p, proof, "203.0.113.6")).status == "verified"   # cached
        # forged proof → failed + banned
        f = make_cert("pow", difficulty=1 << 40); created.append(f["pubkey"])   # no random nonce meets this
        bad = identity_proof.make_proof(f, os.urandom(16))
        bad_cert = f
        adm = await gate.admit(bad_cert["pubkey"], bad_cert, bad, "203.0.113.7")
        assert adm.status == "failed", adm
        with factory() as conn:
            assert is_banned(conn, bad_cert["pubkey"])
            assert get(conn, bad_cert["pubkey"])["status"] == "failed"
        assert (await gate.admit(bad_cert["pubkey"], bad_cert, bad, "203.0.113.7")).status == "banned"
        # anchor mismatch → invalid; stale pow for an email identity → still verified
        e2 = make_cert("email", issued_at="2026-08-17T11:00:00Z", pubkey=e["pubkey"])
        assert (await gate.admit(e["pubkey"], e2, None, None)).status == "invalid"
        stale = make_cert("pow", pubkey=e["pubkey"])
        assert (await gate.admit(e["pubkey"], stale, None, None)).status == "verified"
        # pow → email upgrade keeps first_seen and becomes verified
        up = make_cert("email", pubkey=p["pubkey"])
        with factory() as conn:
            before = get(conn, p["pubkey"])["first_seen_at"]
        assert (await gate.admit(p["pubkey"], up, None, None)).status == "verified"
        with factory() as conn:
            row = get(conn, p["pubkey"])
            assert row["method"] == "email" and row["first_seen_at"] == before and row["contacts"] == 5   # the busy admit was a contact too
        # per-address backstop
        for _ in range(FAILS_PER_ADDR_HOUR):
            gate._note_failure("198.51.100.1")
        q = make_cert("pow"); created.append(q["pubkey"])
        qp = identity_proof.make_proof(q, os.urandom(16))
        assert (await gate.admit(q["pubkey"], q, qp, "198.51.100.1")).status == "rate_limited"
        # succession: a banned email identity changes password → the new key,
        # whose certificate names it as predecessor, is banned on sight and
        # inherits the witnessed age; a clean predecessor carries age + contacts
        old = make_cert("email", issued_at="2026-08-01T00:00:00Z"); created.append(old["pubkey"])
        for _ in range(3):
            assert (await gate.admit(old["pubkey"], old, None, "203.0.113.20")).status == "verified"
        with factory() as conn:
            mark_failed(conn, old["pubkey"], "203.0.113.20", "gate_lie")
            with conn.cursor() as cur:            # make its witnessed age visibly old
                cur.execute("UPDATE p2p_identities SET first_seen_at = now() - interval '40 days' WHERE pubkey = %s",
                            (old["pubkey"],))
            conn.commit()
        heir = make_cert("email", issued_at="2026-08-18T12:00:00Z"); created.append(heir["pubkey"])
        heir["predecessor"] = old["pubkey"]
        heir["sig"] = authority.sign(birth_cert.canonical_payload(heir)).hex()
        adm = await gate.admit(heir["pubkey"], heir, None, "203.0.113.21")
        assert adm.status == "failed", adm                       # the ban survived the password change
        with factory() as conn:
            row = get(conn, heir["pubkey"])
            assert is_banned(conn, heir["pubkey"]) and row["fail_reason"] == "succession"
            assert row["predecessor"] == old["pubkey"] and row["succeeded_by"] is None
            assert (datetime.now(timezone.utc) - row["first_seen_at"]).days >= 39     # age carried
            assert get(conn, old["pubkey"])["succeeded_by"] == heir["pubkey"]
        # a clean identity: contacts and age carry, status stays verified; token-mates
        # link even when the named predecessor is unknown here (multi-hop)
        vet = make_cert("email", issued_at="2026-06-01T00:00:00Z"); created.append(vet["pubkey"])
        vet["email_token"] = "77" * 32
        vet["sig"] = authority.sign(birth_cert.canonical_payload(vet)).hex()
        for _ in range(5):
            assert (await gate.admit(vet["pubkey"], vet, None, "203.0.113.30")).status == "verified"
        with factory() as conn, conn.cursor() as cur:
            cur.execute("UPDATE p2p_identities SET first_seen_at = now() - interval '70 days' WHERE pubkey = %s",
                        (vet["pubkey"],))
            conn.commit()
        heir2 = make_cert("email", issued_at="2026-08-18T12:30:00Z"); created.append(heir2["pubkey"])
        heir2["email_token"] = "77" * 32
        heir2["predecessor"] = os.urandom(32).hex()              # a hop this node never met
        heir2["sig"] = authority.sign(birth_cert.canonical_payload(heir2)).hex()
        assert (await gate.admit(heir2["pubkey"], heir2, None, "203.0.113.31")).status == "verified"
        with factory() as conn:
            row = get(conn, heir2["pubkey"])
            assert row["contacts"] == 1 + 5 and (datetime.now(timezone.utc) - row["first_seen_at"]).days >= 69
            assert get(conn, vet["pubkey"])["succeeded_by"] == heir2["pubkey"]
            assert not is_banned(conn, heir2["pubkey"])
        assert (await gate.admit(heir2["pubkey"], heir2, None, "203.0.113.31")).status == "verified"
        with factory() as conn:
            assert get(conn, heir2["pubkey"])["contacts"] == 7      # idempotent: nothing carried twice
        # ripening is computed, not stored
        assert not is_ripe(make_cert(issued_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")))
        assert is_ripe(p)

    try:
        asyncio.run(run())
        print("selftest OK")
    finally:
        with factory() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM p2p_node_bans WHERE pubkey = ANY(%s)", (created,))
            cur.execute("DELETE FROM p2p_identities WHERE pubkey = ANY(%s)", (created,))


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Identity registry")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--dsn", default="postgresql://musicai:supervisor@localhost:5432/music_ai")
    args = ap.parse_args()
    if args.selftest:
        logging.basicConfig(level=logging.INFO)
        _selftest(args.dsn)
    else:
        ap.print_help()
