"""No node path takes a small-order key (BACKLOG B-56, SEC-P2P3 B-B10).

OpenSSL — Python's `cryptography` — verifies a signature under the identity
point's key (01 00…00) when the signature is 01 00…00 | 00…00, whatever the
message: R is the identity, S is zero, and S·B = R + h·A holds for every h.
A key anyone can sign for. Every path verifies through one function,
node_identity.verify_signature (libsodium, which refuses such keys); each
surface below is checked with that key and that signature, and with a real
key beside it, so a refusal is the verify's and not the surface's shape."""

import hashlib
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from desktop import node_identity  # noqa: E402
from desktop.p2p import (admission, chat_wire, diag_protocol, peer_auth,  # noqa: E402
                         birth_cert as launcher_birth, invite_tokens as launcher_grants,
                         record_sig as launcher_records)
import backend.birth_authority as backend_birth  # noqa: E402
import backend.invite_tokens as backend_grants  # noqa: E402
import backend.record_sig as backend_records  # noqa: E402

nacl_signing = pytest.importorskip("nacl.signing")

IDENTITY_KEY = "01" + "00" * 31
UNIVERSAL_SIG = bytes.fromhex("01" + "00" * 63)

# libsodium's list, which ignores the sign bit; the Worker's SMALL_ORDER_KEYS
# (worker/birth.js) is the same seven, also either sign bit.
SMALL_ORDER = [
    "0000000000000000000000000000000000000000000000000000000000000000",
    "0100000000000000000000000000000000000000000000000000000000000000",
    "26e8958fc2b227b045c3f489f2ef98f0d5dfac05d3c63339b13802886d53fc05",
    "c7176a703d4dd84fba3c0b760d10670f2a2053fa2c39ccc64ec7fd7792ac037a",
    "ecffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f",
    "edffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f",
    "eeffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f",
]
EVERY_ENCODING = SMALL_ORDER + [k[:62] + f"{int(k[62:], 16) | 0x80:02x}" for k in SMALL_ORDER]


class Signer:
    def __init__(self, pub: str, sign):
        self.pub, self.sign = pub, sign


def _real(seed: int) -> Signer:
    key = nacl_signing.SigningKey(bytes([seed]) * 32)
    return Signer(key.verify_key.encode().hex(), lambda m: key.sign(m).signature)


REAL, OTHER = _real(7), _real(9)
NOBODY = Signer(IDENTITY_KEY, lambda m: UNIVERSAL_SIG)
SIGNERS = pytest.mark.parametrize("who, holds", [(REAL, True), (NOBODY, False)], ids=["real", "small-order"])


def test_the_vector_is_one_openssl_takes():
    """Why the item exists: if `cryptography` ever refuses it too, the
    vector shows nothing and this test can go."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    for message in (b"", b"anything", b"sautium-request:v1\n"):
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(IDENTITY_KEY)).verify(UNIVERSAL_SIG, message)


@SIGNERS
def test_the_one_verify(who, holds):
    assert node_identity.verify_signature(b"m", who.sign(b"m"), who.pub) is holds


@pytest.mark.parametrize("key", EVERY_ENCODING)
def test_the_one_verify_refuses_every_small_order_encoding(key):
    assert node_identity.verify_signature(b"m", UNIVERSAL_SIG, key) is False


def test_the_one_verify_says_no_to_what_is_not_a_key_or_a_signature():
    sig = REAL.sign(b"m")
    for pub, signature in ((REAL.pub[:-2], sig), ("zz" * 32, sig), (None, sig), (REAL.pub, sig[:63]),
                           (REAL.pub, None), (REAL.pub, sig + b"\x00"), (REAL.pub, sig.hex())):
        assert node_identity.verify_signature(b"m", signature, pub) is False
    # No signature is not the message's first 64 bytes read as one (PyNaCl's
    # combined form).
    assert node_identity.verify_signature(sig + b"m", None, REAL.pub) is False
    # A message that is not bytes is its caller's bug, said loudly.
    with pytest.raises(TypeError):
        node_identity.verify_signature("m", sig, REAL.pub)


def test_the_one_verify_takes_any_bytes_like_signature():
    sig = REAL.sign(b"m")
    for form in (sig, bytearray(sig), memoryview(sig)):
        assert node_identity.verify_signature(b"m", form, REAL.pub) is True


@SIGNERS
def test_records(who, holds):
    payload = b"sautium-features:v4:..."
    for mirror in (launcher_records, backend_records):
        assert mirror.verify(payload, who.sign(payload).hex(), who.pub) is holds
        root = "ab" * 32
        stamp = who.sign(mirror.timestamp_payload(root, "2026-12-05", "cd" * 32)).hex()
        assert mirror.verify_timestamp(root, "2026-12-05", "cd" * 32, stamp, who.pub) is holds


@SIGNERS
def test_grants(who, holds):
    issued, expires = int(time.time()), int(time.time()) + 3600
    for mirror in (launcher_grants, backend_grants):
        payload = mirror.grant_payload("t-1", ["can_message"], OTHER.pub, issued, expires)
        grant = {"v": mirror.GRANT_VERSION, "token_id": "t-1", "rights": ["can_message"],
                 "guest_pubkey": OTHER.pub, "issued_at": issued, "expires_at": expires,
                 "issuer_pubkey": who.pub, "sig": who.sign(payload).hex()}
        assert mirror.verify_grant(grant, who.pub) is holds


@SIGNERS
def test_rotation_notices(who, holds):
    """Both keys vouch for a notice: neither may be a key anyone signs for."""
    def notice(old: Signer, new: Signer):
        message = node_identity._canonical_notice({
            "type": "key_rotation", "v": 1, "old_public_key": old.pub, "new_public_key": new.pub,
            "new_invite_code": "someone#0000-0000-0000", "rotated_at": "2026-12-05T10:00:00Z"})
        return node_identity.parse_rotation_notice(message, old.sign(message), new.sign(message))
    assert (notice(who, OTHER) is not None) is holds
    assert (notice(OTHER, who) is not None) is holds


def _handshake(who: Signer, responder: Signer) -> dict:
    name = "someone"
    body = {"public_key_hex": who.pub, "username": name,
            "invite_code": node_identity.make_invite_code(name, bytes.fromhex(who.pub))}
    ts = int(time.time())
    sig = who.sign(chat_wire.handshake_payload(ts, chat_wire.key_digest(responder.pub), who.pub, name))
    return {**body, "handshake_ts": ts, "handshake_sig": sig.hex()}


@SIGNERS
def test_the_classic_handshake_on_the_launchers_surface(who, holds):
    from desktop.p2p.sync_server import SyncServer
    assert chat_wire.handshake_signed(_handshake(who, OTHER), OTHER.pub,
                                      SyncServer._verify_peer_sig_bytes) is holds


@SIGNERS
def test_the_classic_handshake_and_signed_paths_on_the_docker_surface(who, holds):
    from routers import peer_chat
    assert chat_wire.handshake_signed(
        _handshake(who, OTHER), OTHER.pub,
        lambda pk, message, sig: peer_chat._verify_ed25519(pk, message.decode("utf-8"), sig)) is holds
    signed = f"sautium-relay-wake:{int(time.time())}:t-1:someone#0000"
    assert peer_chat._verify_ed25519(who.pub, signed, who.sign(signed.encode()).hex()) is holds


@SIGNERS
def test_the_chat_wire(who, holds):
    sent_at = datetime(2026, 12, 5, tzinfo=timezone.utc)
    statement = chat_wire.message_statement(who.pub, OTHER.pub, "0b0e5a2e-4f5b-4b8e-9b8a-1d2c3e4f5a6b",
                                            sent_at, "hello")
    assert chat_wire.verify(who.pub, statement, who.sign(statement).hex()) is holds


@SIGNERS
def test_the_peer_surfaces_request_signatures(who, holds):
    body = b'{"names": []}'
    headers = peer_auth.sign_headers(who.sign, who.pub, OTHER.pub, "POST", "/api/mb/slice", body)
    pubkey, error = peer_auth.verify_request(headers, OTHER.pub, "POST", "/api/mb/slice", body)
    assert (pubkey == who.pub and error is None) is holds
    if not holds:
        assert error == "identity signature invalid"


@SIGNERS
def test_the_tls_channels_binding(who, holds):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    tls_key = ec.generate_private_key(ec.SECP256R1())
    spki = tls_key.public_key().public_bytes(serialization.Encoding.DER,
                                             serialization.PublicFormat.SubjectPublicKeyInfo)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "n")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(tls_key.public_key()).serial_number(1)
            .not_valid_before(now).not_valid_after(now + timedelta(days=1))
            .add_extension(x509.UnrecognizedExtension(
                x509.ObjectIdentifier(peer_auth.TLS_BINDING_OID),
                peer_auth.tls_binding_value(who.sign, who.pub, spki)), critical=False)
            .sign(tls_key, hashes.SHA256()))
    bound = peer_auth.tls_bound_pubkey(cert.public_bytes(serialization.Encoding.DER))
    assert (bound == who.pub) is holds


@SIGNERS
def test_certificates(who, holds):
    for mirror in (launcher_birth, backend_birth):
        cert = {"v": mirror.CERT_VERSION, "issuer": who.pub, "pubkey": OTHER.pub,
                "issued_at": "2026-12-05T10:00:00Z", "method": "pow", "difficulty": 32,
                "params_version": 1, "email_token": None, "email_class": None,
                "email_domain_token": None, "predecessor": None}
        cert["sig"] = who.sign(mirror.canonical_payload(cert)).hex()
        assert mirror.verify_certificate(cert, trusted=[who.pub]) is holds


@SIGNERS
def test_a_share_files_trailer(who, holds):
    import share
    digest = hashlib.sha256(b"the lines").digest()
    assert share._verify_signature(who.pub, digest, who.sign(share.SIGN_PREFIX + digest).hex()) is holds


@SIGNERS
def test_the_gates_quote(who, holds):
    core = {"v": admission.QUOTE_VERSION, "server": who.pub, "client": OTHER.pub, "action": ""}
    assert admission.verify_quote(core, admission.sign_quote(who.sign, core), who.pub) is holds


@SIGNERS
def test_a_support_warrant(who, holds):
    warrant = diag_protocol.sign_warrant(who.sign, target=OTHER.pub, scopes=["system"], issuer=who.pub)
    assert diag_protocol.verify_warrant(warrant, OTHER.pub, issuer=who.pub) == (
        (True, None) if holds else (False, "bad signature"))


@SIGNERS
def test_receipts_and_vouchers(who, holds):
    from desktop.p2p import chat_client
    ct_hash = "ef" * 32
    receipt = {"public_key_hex": who.pub, "message_uuid": "m-1", "ciphertext_sha256": ct_hash,
               "signature": who.sign(chat_wire.delivery_payload("m-1", ct_hash).encode()).hex()}
    assert chat_client.verify_delivery_receipt(receipt, who.pub, "m-1", ct_hash) is holds
    voucher = chat_wire.make_mail_voucher(who.sign, OTHER.pub)
    assert chat_wire.mail_voucher_holds(voucher, OTHER.pub, who.pub, chat_client._verify) is holds


@SIGNERS
def test_slice_receipts(who, holds, monkeypatch):
    """A catalogue slice's receipt, MB's and LB's, under a certificate the
    authority did sign for the key: the receipt is still the key's to make."""
    import base64
    import gzip

    from desktop.p2p import lb_slice_queries, mb_slice_queries
    from tests.slice_certs import certificate, certified, trust

    trust(monkeypatch)
    gid = "0b0c25f4-f31c-46a5-a4fb-ccbf53d663bd"
    mb = {"dump_version": "20260916-002105", "artists_matched": {"Jon Hopkins": [1]}, "truncated": [],
          "tables": {"mb_artist": [[1, gid, "Jon Hopkins", "Jon Hopkins"] + [None] * 15]}}
    lb = {"dump_version": "20260915-000002", "artist": [1200, 340], "truncated": False,
          "recordings": [["11111111-1111-4111-8111-111111111111", 900, 250, [gid]]]}
    for queries, key, one in ((mb_slice_queries, "Jon Hopkins", mb), (lb_slice_queries, gid, lb)):
        blob = (queries.name_blob if queries is mb_slice_queries else queries.slice_blob)(key, one)
        entry = certified({"dump_version": one["dump_version"], "author_pubkey": who.pub,
                           "sig": who.sign(queries.receipt_message_for(blob)).hex(),
                           "blob_gz": base64.b64encode(gzip.compress(blob)).decode("ascii")},
                          certificate(who.pub))
        assert (queries.verify_slice_entry(key, entry) is not None) is holds


def test_nothing_verifies_an_ed25519_signature_but_the_one_verify():
    """The node's code holds no other Ed25519 verify — a new one would take
    small-order keys again: no `Ed25519PublicKey` at all (imported, aliased
    or reached as an attribute), no libsodium verify by its bindings, and no
    `.verify(…)` on a key a `VerifyKey`, `from_public_bytes`, `public_key()`
    or `load_*_public_key` made — in the call or bound to a name first — but
    the one. release_verify checks release tags against the keys the
    installed tree lists (desktop/release_signers), the owner's, with no
    peer's key in reach; metabrainz_key checks MetaBrainz's dumps by one RSA
    key pinned in its source."""
    import ast
    repo = BACKEND.parent
    allowed = {("desktop/release_verify.py", "Ed25519PublicKey"),
               ("desktop/release_verify.py", "from_public_bytes.verify"),
               ("desktop/node_identity.py", "VerifyKey.verify"),
               ("backend/metabrainz_key.py", "load_pem_public_key.verify")}
    bindings = {"crypto_sign_open", "crypto_sign_verify_detached"}
    makers = {"VerifyKey", "from_public_bytes", "public_key", "load_pem_public_key",
              "load_der_public_key", "load_ssh_public_key"}

    def callee(call):
        return getattr(call.func, "id", getattr(call.func, "attr", None))

    found = []
    for part in ("backend", "desktop", "mcp", "scripts/setup.py", "scripts/host_agent.py"):
        path = repo / part
        for f in ([path] if path.suffix == ".py" else sorted(path.rglob("*.py"))):
            rel = f.relative_to(repo).as_posix()
            if "/tests/" in rel or f.name.startswith("test_"):
                continue
            tree = ast.parse(f.read_text(encoding="utf-8"), filename=rel)
            keys = {t.id: callee(node.value) for node in ast.walk(tree) if isinstance(node, ast.Assign)
                    and isinstance(node.value, ast.Call) and callee(node.value) in makers
                    for t in node.targets if isinstance(t, ast.Name)}
            for node in ast.walk(tree):
                if ((isinstance(node, (ast.ImportFrom, ast.Import))
                     and any(a.name.rsplit(".", 1)[-1] == "Ed25519PublicKey" for a in node.names))
                        or (isinstance(node, ast.Attribute) and node.attr == "Ed25519PublicKey")):
                    what = "Ed25519PublicKey"
                elif ((isinstance(node, (ast.ImportFrom, ast.Import)) and any(a.name in bindings for a in node.names))
                        or (isinstance(node, ast.Attribute) and node.attr in bindings)
                        or (isinstance(node, ast.Name) and node.id in bindings)):
                    what = "libsodium binding"
                elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "verify":
                    made = node.func.value
                    if isinstance(made, ast.Call) and callee(made) in makers:
                        what = callee(made) + ".verify"
                    elif isinstance(made, ast.Name) and made.id in keys:
                        what = keys[made.id] + ".verify"
                    else:
                        continue
                else:
                    continue
                if (rel, what) not in allowed:
                    found.append(f"{rel}:{node.lineno} {what}")
    assert found == []
