"""Node-side identity (birth) certificate handling: verify, store, request.

A certificate is the network authority's signed statement {pubkey,
issued_at, method, difficulty, params_version, [email_token, email_class]}
— "the network first saw this identity then, under this policy". The node
keeps its own certificate next to its identity files. It follows the
identity to another machine either by re-requesting from the Worker
(issuance is idempotent — same certificate comes back; an email-verified
identity gets its method:email certificate back too) or inside the
identity file with the key and the proof (desktop/identity_file, since
2026-11-26), which needs neither email nor connectivity.

Certificates are issued by the Cloudflare Worker (worker/verify.js) — the
network's only always-on component. TRUSTED_AUTHORITIES and the payload
format have THREE mirrors: this file, backend/birth_authority.py (launcher
build cannot import backend modules) and worker/birth.js (both Workers' own,
since LASTFM-WORKER-1). Update all three together.
"""

import json
import logging
import re
from pathlib import Path
from typing import NamedTuple, Optional

logger = logging.getLogger(__name__)

# [0] is the active signing key (its private half is the Worker's
# BIRTH_SIGNING_KEY secret); later entries would be co-authorities.
TRUSTED_AUTHORITIES = [
    "a9f40f70a796926828d894d4384655963ae5bdce38d2c502ede75792552d33cd",
]

# v2 (2026-08-17): the birth certificate and the proof-of-work certificate are
# one type. `method: pow` is the anonymous path — its holder must present a
# separate proof mined over this certificate's signature (identity_pow.py);
# `method: email` carries no work requirement and adds the Worker-peppered
# email_token (equality = same mailbox, the similarity hard link and the
# succession key) plus a coarse email_class. `difficulty` is the expected
# number of ~2 GiB Argon2id attempts pinned at issuance; `issued_at` is the
# first-issuance moment (idempotent, the age anchor).
# v3 (2026-08-18) adds email_domain_token — the peppered DOMAIN of the
# mailbox: a similarity axis on its own (a rare domain shared by many
# identities) that the whole-address token cannot express; empty on email
# records migrated before the field existed until their next email touch.
# v4 (2026-08-18) adds predecessor — the pubkey that held this mailbox
# before this one registered it (a password change makes a new key; the
# notary names the link, nodes carry witnessed age AND bans across it).
# Email records only, empty otherwise.
CERT_VERSION = 4
CERT_METHODS = ("pow", "email")
EMAIL_CLASSES = ("major", "other", "disposable")

# A node with an account whose certificate the authority did not give (not
# reached, or not answering yet) asks again at its failure's deadline: the
# first RETRY_FIRST_S on, each next one twice as far, up to RETRY_LAST_S, and
# never before the wait a 429 named — on both runtimes. The launcher also asks
# at an event that says the internet answers again, when its last ask did not
# reach the authority (P2PManager._authority_may_answer), never sooner than
# REACH_FLOOR_S after it: a stream that reconnects again and again costs the
# authority one ask a minute at most, and one that refused nothing more.
RETRY_FIRST_S = 300
RETRY_LAST_S = 3600
REACH_FLOOR_S = 60

_ISSUED_AT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_EMAIL_TOKEN_RE = re.compile(r"^[0-9a-f]{64}$")


def canonical_payload(cert: dict) -> bytes:
    """Fixed eleven-field payload; the three email fields and the predecessor
    are empty for pow. Mirrors birthPayload() in worker/birth.js."""
    return (
        f"sautium-birth:v{CERT_VERSION}:{cert['pubkey']}:{cert['issued_at']}:"
        f"{cert['method']}:{int(cert['difficulty'])}:{int(cert['params_version'])}:"
        f"{cert.get('email_token') or ''}:{cert.get('email_class') or ''}:"
        f"{cert.get('email_domain_token') or ''}:{cert.get('predecessor') or ''}"
    ).encode("utf-8")


def _valid_shape(cert: dict, trusted: list) -> bool:
    if cert.get("v") != CERT_VERSION or cert.get("issuer") not in trusted:
        return False
    if cert.get("method") not in CERT_METHODS:
        return False
    if not isinstance(cert.get("issued_at"), str) or not _ISSUED_AT_RE.match(cert["issued_at"]):
        return False
    difficulty, params_version = cert.get("difficulty"), cert.get("params_version")
    if not (isinstance(difficulty, int) and not isinstance(difficulty, bool) and difficulty >= 1):
        return False
    if not (isinstance(params_version, int) and not isinstance(params_version, bool) and params_version >= 1):
        return False
    token, klass, domain = cert.get("email_token"), cert.get("email_class"), cert.get("email_domain_token")
    predecessor = cert.get("predecessor")
    if cert["method"] == "email":
        return (isinstance(token, str) and bool(_EMAIL_TOKEN_RE.match(token))
                and klass in EMAIL_CLASSES
                and (not domain or (isinstance(domain, str) and bool(_EMAIL_TOKEN_RE.match(domain))))
                and (not predecessor or (isinstance(predecessor, str) and bool(_EMAIL_TOKEN_RE.match(predecessor))
                                         and predecessor != cert.get("pubkey"))))
    return not token and not klass and not domain and not predecessor


def verify_certificate(cert: dict,
                       trusted: Optional[list] = None) -> bool:
    """Offline check that a certificate was signed by a trusted authority."""
    from desktop.node_identity import verify_signature
    try:
        if not _valid_shape(cert, trusted or TRUSTED_AUTHORITIES):
            return False
        if len(bytes.fromhex(cert["pubkey"])) != 32:
            return False
        return verify_signature(canonical_payload(cert), bytes.fromhex(cert["sig"]), cert["issuer"])
    except (KeyError, ValueError, TypeError):
        return False


def _cert_path() -> Path:
    from desktop.node_identity import CERT_FILENAME, _identity_dir
    return _identity_dir() / CERT_FILENAME


def _write(cert: dict) -> None:
    from desktop.node_identity import CERT_FILENAME, _identity_dir, write_identity_document
    write_identity_document(_identity_dir(), CERT_FILENAME,
                            json.dumps(cert, indent=2).encode("utf-8"), cert["pubkey"])


def proof_path() -> Path:
    from desktop.node_identity import _identity_dir
    from desktop.p2p.identity_proof import PROOF_FILENAME
    return _identity_dir() / PROOF_FILENAME


def load_proof() -> Optional[dict]:
    """This node's identity proof, only if it binds to the stored
    certificate (structural check — the worker re-verifies the work)."""
    from desktop.p2p import identity_proof
    cert = load_certificate()
    if cert is None:
        return None
    proof = identity_proof.load_proof(proof_path())
    return proof if identity_proof.proof_binds(proof, cert) else None


def _own_pubkey_hex() -> Optional[str]:
    from desktop.node_identity import get_account_info
    info = get_account_info()
    return (info or {}).get("public_key_hex")


def load_certificate() -> Optional[dict]:
    """This node's stored certificate, or None. Verified on every load so a
    tampered file degrades to 'no certificate' instead of a bad claim; a
    certificate for a different key (another account once used on this
    machine) counts as absent too — presenting it would be a protocol
    violation in the peer's eyes, not a harmless mismatch."""
    p = _cert_path()
    if not p.exists():
        return None
    try:
        cert = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not verify_certificate(cert):
        return None
    own = _own_pubkey_hex()
    if own and cert["pubkey"].lower() != own.lower():
        logger.warning("stored identity cert belongs to %s, not this node — ignoring",
                       cert["pubkey"][:8])
        return None
    return cert


_served = (None, None)       # (the file's mtime_ns, its verified certificate)


def served_certificate() -> Optional[dict]:
    """This node's certificate as its /health serves it — the certificate
    only, never the proof, whose mined_at the Worker does not publish. Read
    and verified once per version of the file, not on every probe."""
    global _served
    try:
        mtime = _cert_path().stat().st_mtime_ns
    except OSError:
        return None
    if _served[0] != mtime:
        _served = (mtime, load_certificate())
    return _served[1]


def save_certificate(cert: dict) -> bool:
    """Persist this node's certificate (e.g. fresh from the master).
    Rejects invalid signatures and certificates for a different identity."""
    if not verify_certificate(cert):
        logger.warning("birth cert rejected: bad signature/format")
        return False
    own = _own_pubkey_hex()
    if own and cert["pubkey"].lower() != own.lower():
        logger.warning("birth cert rejected: subject %s is not this node",
                       cert["pubkey"][:8])
        return False
    _write(cert)
    logger.info("identity cert stored (issued_at=%s method=%s)",
                cert["issued_at"], cert["method"])
    return True


def request_certificate(pubkey_hex: Optional[str] = None,
                        sign_fn=None) -> Optional[dict]:
    """Request (or idempotently re-fetch) a certificate from the Worker
    authority. The request is signed by the subject key itself — only the
    key's owner can trigger first issuance.

    Defaults to this node's saved identity; pass pubkey_hex + sign_fn for a
    derived-but-not-yet-saved identity (wizard flows). The verified result
    is persisted next to the identity either way — the derivation is
    deterministic, so the file stays valid after create_account()."""
    return ask_certificate(pubkey_hex, sign_fn).cert


class Asked(NamedTuple):
    """An ask's outcome: the certificate stored, else whether the authority
    answered (a refusal: an event that says the internet answers says
    nothing new of it) and the wait its 429 named."""
    cert: Optional[dict]
    answered: bool
    retry_after: Optional[int] = None


def ask_certificate(pubkey_hex: Optional[str] = None, sign_fn=None) -> Asked:
    """request_certificate, with what the authority's answer said. For this
    node's saved identity, the certificate is stored only while that identity
    is still this node's: an ask signed before a rotation that answers after
    it is the old key's, and its file would push the new key's aside."""
    own = pubkey_hex is None
    if own:
        from desktop.node_identity import get_account_info, sign_message
        info = get_account_info()
        if not info:
            return Asked(None, False)
        pubkey_hex = info["public_key_hex"]
        sign_fn = sign_message

    pubkey = pubkey_hex.lower()
    signature = sign_fn(f"birth:{pubkey}".encode("utf-8")).hex()

    from desktop.p2p.email_verify import post_worker
    answer = post_worker("/birth-certificate", {
        "pubkey_hex": pubkey,
        "signature": signature,
    })
    cert = answer.body
    if (not isinstance(cert, dict) or cert.get("pubkey") != pubkey
            or not verify_certificate(cert)):
        if answer.answered:
            logger.warning("birth cert request refused or returned an invalid cert")
        return Asked(None, answer.answered, answer.retry_after)
    if own and (_own_pubkey_hex() or "").lower() != pubkey:
        logger.info("birth cert for %s… not stored: the identity changed while it was asked",
                    pubkey[:8])
        return Asked(None, True)

    _write(cert)
    logger.info("identity cert obtained (issued_at=%s method=%s)",
                cert["issued_at"], cert["method"])
    return Asked(cert, True)


def ensure_certificate() -> Optional[dict]:
    """This node's certificate: stored copy, or a silent fetch from the
    Worker when missing (issuance is idempotent — a re-fetch after moving
    devices returns the original birth date). A stored `method: pow`
    certificate is re-fetched too: the identity is portable (same
    login+password on another device), so the email upgrade may have
    happened elsewhere — one cheap request keeps this device from mining
    and presenting a superseded certificate. Unreachable Worker → the
    stored copy stands."""
    cert = load_certificate()
    if cert is not None and cert["method"] != "pow":
        return cert
    return request_certificate() or cert
