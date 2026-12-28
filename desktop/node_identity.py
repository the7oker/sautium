"""
Ed25519 node identity and account management for P2P networking.

Supports two modes:
1. Random identity: auto-generated Ed25519 keypair (legacy, per-installation)
2. Account identity: deterministic Ed25519 keypair derived from username+password
   via Argon2id KDF (portable across devices)

Identity files are stored in %APPDATA%/Sautium/node_identity/.

Requires: `cryptography`, `argon2-cffi` (for accounts), `PyNaCl` (every signature check —
`verify_signature`, the one verify — and chat encryption).
"""

import base64
import datetime
import hashlib
import json
import logging
import os
import re
import secrets
import ssl
import shutil
import stat
import threading
import unicodedata
from pathlib import Path
from typing import Callable, Optional

import psycopg2

from desktop.config_manager import keep_damaged, sync_file, write_whole
from desktop import console_command

logger = logging.getLogger(__name__)

try:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives import serialization
    HAS_CRYPTO = True
except ImportError:
    HAS_CRYPTO = False
    logger.info("cryptography package not installed — node identity disabled")

try:
    from argon2.low_level import hash_secret_raw, Type
    HAS_ARGON2 = True
except ImportError:
    HAS_ARGON2 = False

# Argon2id parameters for key derivation: a thousand times the cost of the
# first release's t=4 over 256 MiB, at half the memory and twice the passes
# (SECURITY-PRE-RELEASE §9.13: the same memory traffic a guess, 290-315 MiB
# left beside Nano on a 1 GB board). 5–11 min on a desktop (11 measured on
# the development laptop under load, 2026-11-26), 12 on a 16 GB Pi 5, 26 on
# a 1 GB one — paid once, in the background (identity_birth).
# Part of every key: a change here is a new key for every account.
ARGON2_TIME_COST = 8000
ARGON2_MEMORY_COST = 131072  # 128 MiB
ARGON2_PARALLELISM = 2
ARGON2_HASH_LEN = 32

# The sign-in hash (account.json's `signin`): what a sign-in checks instead
# of deriving the key again. The same time as the first release's key at the
# key's memory (t=8 over 128 MiB): a stolen disk yields the password no
# cheaper than it did, and it holds the key or the password already.
SIGNIN_TIME_COST = 8
SIGNIN_MEMORY_COST = 131072
SIGNIN_PARALLELISM = 2

# One GPU's guesses a second against this derivation, at the cost it was
# counted for (SECURITY-PRE-RELEASE §9.2, §9.10): 86 measured on an RTX 4090
# Laptop GPU at t=4 and 256 MiB, rounded up to 300 for one top desktop card,
# so a time counted from it errs short. A guess is t passes over m, so the
# rate at another cost scales by t·m (a little long below 256 MiB: at 128 a
# card measured 9–18 % more guesses, not twice). The password estimate reads
# it beside the constants above (desktop/password_strength), so a new cost
# moves the time shown and nothing else.
ONE_GPU_GUESSES_PER_SECOND = 300
ONE_GPU_COUNTED_AT = (4, 262144)          # (time cost, memory cost in KiB)


def _identity_dir() -> Path:
    """Return the directory for identity files."""
    from desktop.config_manager import get_config_dir
    d = get_config_dir() / "node_identity"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _move_aside(d: Path, name: str) -> Optional[Path]:
    """The identity folder's file `name`, moved whole to a folder of its own,
    replaced-<when>-<random>/ (two moves in one tick of a coarse clock — a
    bundle's certificate, then its proof — get two). Returns the folder it
    went to, or None when there was none."""
    import tempfile
    path = d / name
    if not path.exists():
        return None
    aside = Path(tempfile.mkdtemp(dir=d, prefix="replaced-" + datetime.datetime.now(
        datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + "-"))
    try:
        path.rename(aside / name)
    except FileNotFoundError:
        aside.rmdir()                # moved meanwhile by another writer: nothing of ours to keep
        return None
    except OSError:
        aside.rmdir()
        raise
    return aside


def _move_info_aside(d: Path) -> Optional[Path]:
    """The info of an identity whose key is gone, moved aside — beside a new
    key it would name the identity that is gone."""
    return _move_aside(d, "node_info.json")


CERT_FILENAME = "birth_certificate.json"
INFO_FILENAME = "node_info.json"


def _document_key(path: Path) -> Optional[str]:
    """The key (lower-case hex) an identity document on disk names, read by
    its shape alone — this is about keeping a file, not trusting it: a
    certificate of an older version or a retired issuer is still someone's.
    None for no file, or one that names no key."""
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    key = doc.get("pubkey") if isinstance(doc, dict) else None
    return key.lower() if isinstance(key, str) and _PUBKEY_RE.fullmatch(key.lower()) else None


def write_identity_document(d: Path, name: str, data: bytes, pubkey: str) -> None:
    """The one writer of the identity folder `d`'s certificate
    (birth_certificate.json) and proof (identity_proof.json), on either
    runtime: `data`, the document of the key `pubkey`. A document there of
    another key is never written over — it is moved whole to replaced-<when>/
    with an error naming both keys, and `data` written as if no file had been
    there (B-113: a start under another key got its own certificate stored
    over the master's). This key's document, or a file that names no key, is
    written over."""
    held = _document_key(d / name)
    aside = _move_aside(d, name) if held is not None and held != pubkey.lower() else None
    if aside is not None:
        logger.error("The identity folder's %s was of the key %s…, not of this one (%s…): "
                     "moved whole to %s", name, held[:16], pubkey.lower()[:16], aside.name)
    write_whole(d / name, data, mode=0o644)


def _write_exclusive(path: Path, pem: bytes) -> None:
    """`pem` at `path`, created exclusively (FileExistsError) and synced; a
    write that fails takes its file away — no partial key stays."""
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(pem)
            f.flush()
            sync_file(f.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def _link_exclusive(tmp: Path, key: Path, pem: bytes) -> None:
    """`tmp`'s key at `key`, which must not exist (FileExistsError): a hard
    link appears whole or not at all. A filesystem without hard links (a FAT
    drive, some bind mounts of Docker Desktop) gets the file created
    exclusively instead."""
    try:
        os.link(tmp, key)
    except FileExistsError:
        raise
    except OSError:
        _write_exclusive(key, pem)


def _sync_folder(d: Path) -> None:
    """The names in the folder `d` onto the disk, as their bytes are: a power
    cut after this keeps them. Windows has no such call."""
    if os.name != "posix":
        return
    fd = os.open(d, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def place_key(d: Path, pem: bytes, *, keep_info: bool = False) -> None:
    """A new private key (PEM) into the identity folder `d`, never over one:
    FileExistsError when a key is there or lands meanwhile. It is written
    under a temporary name and linked into place, so no reader meets half a
    key, and the info of an identity whose key is gone is moved aside first
    (unless `keep_info`: the info names this same key), so no crash leaves
    a new key beside it; moved back when the key is not placed. A temporary
    key an earlier placement left (a crash, a name Windows would not remove)
    is swept first; once the key is placed, a temporary name that cannot be
    removed is a warning, never a failure."""
    for stale in d.glob(".node_ed25519.key.*"):
        stale.unlink()
    key = d / "node_ed25519.key"
    if key.exists():
        raise FileExistsError(str(key))
    tmp = d / f".node_ed25519.key.{secrets.token_hex(6)}"
    aside = None
    try:
        _write_exclusive(tmp, pem)
        aside = None if keep_info else _move_info_aside(d)
        try:
            _link_exclusive(tmp, key, pem)
        except Exception:
            if aside is not None and not (d / "node_info.json").exists():
                (aside / "node_info.json").rename(d / "node_info.json")
                aside.rmdir()
            raise
        _sync_folder(d)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError as e:
            logger.warning("The temporary key %s could not be removed (%s): the next placement "
                           "sweeps it", tmp.name, e)
    if aside is not None:
        logger.warning("An identity's info without its key moved to %s", aside.name)


def write_info(d: Path, info: dict) -> None:
    """The one writer of the identity folder `d`'s node_info.json. It holds no
    secret, and a Docker node's console reads it from the host."""
    write_whole(d / INFO_FILENAME, json.dumps(info, indent=2).encode("utf-8"), mode=0o644)


def _save_keypair(private_key, info: dict, identity_dir: Optional[Path] = None,
                  exclusive: bool = False) -> str:
    """Save Ed25519 keypair and info to disk. Returns node_id. `exclusive`:
    the key is placed, never over one (place_key: FileExistsError), the info
    of an identity whose key is gone moved aside."""
    d = identity_dir or _identity_dir()
    public_key = private_key.public_key()

    priv_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_pem = public_key.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )

    priv_path = d / "node_ed25519.key"
    if exclusive:
        place_key(d, priv_pem)
    else:
        write_whole(priv_path, priv_pem)

    write_whole(d / "node_ed25519.pub", pub_pem, mode=0o644)
    write_info(d, info)

    # Remove old TLS cert so it gets regenerated with the new node_id in CN
    tls_cert = d / "tls_cert.pem"
    tls_key = d / "tls_key.pem"
    if tls_cert.exists():
        tls_cert.unlink()
    if tls_key.exists():
        tls_key.unlink()

    return info["node_id"]


# ---------------------------------------------------------------------------
# Random identity (legacy)
# ---------------------------------------------------------------------------

def has_identity() -> bool:
    """Whether the identity folder holds this node's identity: its key, which
    is what every reader signs with (p2p_identity.load_signing_key) and what
    the web interface's account setup refuses to write over. node_info.json
    alone is no identity — a key left without it still is one."""
    return (_identity_dir() / "node_ed25519.key").exists()


# Where a node's own seals sit: arms over tables whose sealed rows carry
# author_pubkey and signature as `x`. First its own analysis — segments,
# features, instruments under a source that is not imported, or under none —
# then its own recording bindings (none imported) and its witness statements. Each seal names the key that made it,
# which was this node's: with no identity in sight they say the node had one.
_ANALYSIS_ARMS = (
    "embedding_segments x JOIN embeddings e ON e.id = x.embedding_id"
    " LEFT JOIN analysis_sources s ON s.id = e.analysis_source_id"
    " WHERE x.signature IS NOT NULL AND s.imported IS NOT TRUE",
    "audio_features x LEFT JOIN analysis_sources s ON s.id = x.analysis_source_id"
    " WHERE x.signature IS NOT NULL AND s.imported IS NOT TRUE",
    "track_instruments x LEFT JOIN analysis_sources s ON s.id = x.analysis_source_id"
    " WHERE x.signature IS NOT NULL AND s.imported IS NOT TRUE",
)
_RECORD_ARMS = _ANALYSIS_ARMS + (
    "track_mbids x WHERE x.signature IS NOT NULL AND NOT x.imported",
    "p2p_witness x WHERE x.signature IS NOT NULL",
)
# The node's signing key of record: the key this node signs with, recorded
# by whoever puts it in place or finds it — the backend at each start with a
# key (device_auth.record_identity_state), the web interface's account setup
# and a rotation (device_auth), the launcher's new identity
# (generate_identity) and its check that finds one (ensure_identity), each
# after the key is in place. What the web interface's account setup takes
# back over a lost key.
SIGNING_KEY_SETTING = "identity.signing_key"
SIGNING_KEY_SQL = ("(SELECT value #>> '{}' FROM user_settings"
                   " WHERE key = 'identity.signing_key')")
# The account key the last chat client's run held (ChatClient
# _reintroduce_after_identity_change writes it, the launcher's and — since
# 2026-11-17 — a Docker node's):
# for a node that lost its folder before its first start on this release,
# which recorded no signing key.
BOUND_IDENTITY_SQL = ("(SELECT value #>> '{}' FROM user_settings"
                      " WHERE key = 'p2p.bound_identity')")


def _any(arms, by_key: bool = False) -> str:
    named = " AND lower(x.author_pubkey) = %(key)s" if by_key else ""
    return " OR ".join(f"EXISTS (SELECT 1 FROM {arm}{named})" for arm in arms)


# The analysis records' cutover (backend/db_migrate) decides nothing without
# the node's keys over these.
SEALED_FIRST_HAND_SQL = f"SELECT ({_any(_ANALYSIS_ARMS)}) AS found"
# What says this node had an identity: its signing key of record, the key
# its last P2P run held, or any seal of its own. No start makes a new
# identity over it (ensure_identity), and the web interface's account setup
# makes another only on the owner's word (backend/device_auth.create_account).
OWN_SEALS_SQL = (f"SELECT ({SIGNING_KEY_SQL} IS NOT NULL OR {BOUND_IDENTITY_SQL} IS NOT NULL"
                 f" OR {_any(_RECORD_ARMS)}) AS found")
# Whether the key `%(key)s` (lower-case hex) made any of the seals.
OWN_SEALS_BY_SQL = f"SELECT ({_any(_RECORD_ARMS, by_key=True)}) AS found"
# `%(key)s` (a JSON string) as the node's signing key of record; the row's
# updated_at moves only when the key does.
RECORD_SIGNING_KEY_SQL = """
    INSERT INTO user_settings (key, value) VALUES ('identity.signing_key', %(key)s::jsonb)
    ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = CURRENT_TIMESTAMP
     WHERE user_settings.value IS DISTINCT FROM EXCLUDED.value"""


def names_another_identity(cur, pubkey: str) -> bool:
    """Whether the identity `pubkey` (lower-case hex) is not the one the
    database `cur` reads names as its own: its signing key of record, which
    every start with a key, the account setup and a rotation write
    (SIGNING_KEY_SETTING). A node that lost its folder before its first start
    on this release recorded none: then the key its launcher's last P2P run
    held (p2p.bound_identity), else any key that sealed records there as the
    node's own; with no such seal, any identity is the node's first. Asked
    before an identity is placed over records another one may have signed:
    the account setup's key (backend/device_auth) and an identity file's
    (desktop/identity_file)."""
    cur.execute(f"SELECT {SIGNING_KEY_SQL}, {BOUND_IDENTITY_SQL}")
    recorded, bound = cur.fetchone()
    named = recorded if recorded is not None else bound
    if named is not None:
        return named.lower() != pubkey
    cur.execute(OWN_SEALS_SQL)
    if not cur.fetchone()[0]:
        return False
    cur.execute(OWN_SEALS_BY_SQL, {"key": pubkey})
    return not cur.fetchone()[0]


def another_identity_at(dsn: str, pubkey: str) -> bool:
    """names_another_identity over a connection of its own to `dsn` (the
    launcher; the identity file's command in a Docker node's container)."""
    conn = psycopg2.connect(dsn, connect_timeout=10)
    try:
        with conn, conn.cursor() as cur:
            return names_another_identity(cur, pubkey)
    finally:
        conn.close()


def record_signing_key(dsn: str, pubkey: str) -> None:
    """`pubkey` as the node's signing key of record (SIGNING_KEY_SETTING)."""
    conn = psycopg2.connect(dsn, connect_timeout=10)
    try:
        with conn, conn.cursor() as cur:
            cur.execute(RECORD_SIGNING_KEY_SQL, {"key": json.dumps(pubkey.lower())})
    finally:
        conn.close()


def pubkey_on_disk(d: Path) -> str:
    """The public key (lower-case hex) of the key in the identity folder `d`."""
    key = serialization.load_pem_private_key((d / "node_ed25519.key").read_bytes(), password=None)
    return key.public_key().public_bytes(encoding=serialization.Encoding.Raw,
                                         format=serialization.PublicFormat.Raw).hex()


def _retired(d: Path) -> list:
    """The identities the folder's archives hold (rotate_identity), oldest
    first, as node_info.json's `previous` lists them."""
    entries = []
    for notice in sorted((d / PREVIOUS_DIRNAME).glob(f"*/{ROTATION_FILENAME}")):
        try:
            rotation = json.loads(notice.read_text(encoding="utf-8"))
            info = json.loads((notice.parent / INFO_FILENAME).read_text(encoding="utf-8"))
            entries.append({"public_key_hex": rotation["old_public_key"], "username": info.get("username", ""),
                            "invite_code": info.get("invite_code", ""), "retired_at": rotation["rotated_at"],
                            "dir": notice.parent.name})
        except (OSError, ValueError, KeyError) as e:
            logger.warning("The retired identity in %s cannot be read, and is not listed: %r", notice.parent, e)
    return entries


def mend_info(d: Path, dsn: str) -> Optional[str]:
    """node_info.json, where the folder `d` holds the key and no record of it —
    none, a file that does not read as one (a write a release before 0.3.20
    made in place and a full disk or the power cut), or one with no name
    beside an account that has it (such a file, made again from the key
    alone) — made again from the key, the account file and the archives of
    the identities it retired: without it the node has no name, no invite
    code, no friends. The damaged file is kept beside it. An address changed
    under a release before 0.3.20 is in that file alone and lost with it, so
    the database (`dsn`) forgets that the account's was verified, and the mail
    service is asked.
    Returns what the person is told, None where nothing was damaged. A file
    that refuses to be read raises (OSError): it is not damaged. A start
    takes it by settle_info."""
    if not (d / "node_ed25519.key").exists():
        return None
    path = d / INFO_FILENAME
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        data, info = None, None
    else:
        try:
            info = json.loads(data.decode("utf-8"))
        except ValueError:
            info = None
    whole = isinstance(info, dict) and bool(info.get("public_key_hex"))
    if whole and info.get("username"):
        return None
    account = read_account(d)
    key = serialization.load_pem_private_key((d / "node_ed25519.key").read_bytes(), password=None)
    pubkey = public_hex(key)
    named = account is not None and account.get("pubkey") in (pubkey, None)
    if whole and not named:
        return None                      # a random identity: it never had an account's name
    made = (account_info(account["username"], key, email=account.get("email") or "",
                         anonymous=bool(account.get("anonymous"))) if named else
            {"node_id": pubkey, "public_key_hex": pubkey, "algorithm": "Ed25519"})
    previous = _retired(d)
    if previous:
        made["previous"] = previous
    conn = psycopg2.connect(dsn, connect_timeout=10)
    try:
        with conn, conn.cursor() as cur:
            cur.execute("UPDATE user_profile SET email_verified = FALSE WHERE id = 1")
        kept = keep_damaged(path, data) if data is not None and not whole else None
        write_info(d, made)
        with conn, conn.cursor() as cur:
            cur.execute("NOTIFY sautium_identity")
    finally:
        conn.close()
    logger.warning("The identity's node_info.json was made again from its key (%s…), %s", pubkey[:16],
                   "with its account's name" if named else "with no account")
    return None if kept is None else ("This node's identity record was damaged and was made again from its key. "
                                      f"The damaged file is kept: {kept}.")


def _mend_pubkey(d: Path) -> None:
    """The account file's `pubkey`, where a key lies beside an account that
    says it has none (a version before 2026-12-27 wrote it after the key, and
    a stop came between): such a key lost later would read as one that never
    existed (key_never_existed)."""
    with _account_lock:
        account = read_account(d)
        if account is not None and account.get("pubkey") is None and (d / "node_ed25519.key").exists():
            write_account(d, {**account, "pubkey": pubkey_on_disk(d)})


def settle_info(d: Path, dsn: str) -> Optional[str]:
    """mend_info and _mend_pubkey as a start takes them: one that cannot be
    made — a full disk, a file held by another program, an account file that
    does not read — costs the node its name until a start that can, never
    the start."""
    try:
        said = mend_info(d, dsn)
        _mend_pubkey(d)
        return said
    except (OSError, ValueError) as e:
        logger.error("The identity's node_info.json could not be read or made again, and the node runs "
                     "without its name until a start that can: %s", e)
        return None


def ensure_identity(dsn: str, told: Callable[[str], None] = logger.warning) -> str:
    """This node's identity as a start finds it, before anything P2P runs:
    "present" — the identity folder holds its key, which is put on record
    as the node's signing key (a placement whose recording a crash cut
    short heals here; an info that is missing or damaged is made again,
    settle_info, and `told` is given the words of it); "minted" — it holds
    none and nothing in the database says the node had one (OWN_SEALS_SQL),
    so a new one is generated and recorded;
    "missing" — it holds none and the database does say so: nothing is
    generated, and only the owner's choice makes a new one
    (generate_identity), which makes the records the lost one signed another
    author's. A database that cannot be read or written raises
    (psycopg2.Error) and nothing is generated. A key that lands meanwhile (a
    restore, the web interface's account setup) is the identity: generating
    never writes over one. "account" — it holds no key but an account file:
    the account's key is being made, or its making was stopped
    (identity_birth); nothing is generated over an account."""
    d = _identity_dir()
    if has_identity():
        mended = settle_info(d, dsn)
        if mended is not None:
            told(mended)
        record_signing_key(dsn, pubkey_on_disk(d))
        return "present"
    if read_account(d) is not None:
        return "account"
    conn = psycopg2.connect(dsn, connect_timeout=10)
    try:
        with conn.cursor() as cur:
            cur.execute(OWN_SEALS_SQL)
            had_one = cur.fetchone()[0]
    finally:
        conn.close()
    if had_one:
        return "missing"
    try:
        generate_identity(dsn)
    except FileExistsError:
        if not has_identity():
            raise
        return "present"
    return "minted"


def generate_identity(dsn: Optional[str] = None) -> str:
    """Generate a new random Ed25519 keypair and write it to disk — never
    over a key (place_key: FileExistsError says one is there). With `dsn`,
    the key placed is recorded there as the node's signing key of record —
    after it is placed: a placement that fails leaves the record as it was;
    a crash before the record leaves the key, which the next check records.
    The info of an identity whose key is gone is moved aside
    (replaced-<when>/), not written over."""
    if not HAS_CRYPTO:
        raise RuntimeError("cryptography package required for identity generation")
    if read_account(_identity_dir()) is not None:
        # An account waiting for its key: a random key beside it would be one
        # its password does not make (SEC-S5)
        raise FileExistsError(str(_identity_dir() / ACCOUNT_FILENAME))

    private_key = Ed25519PrivateKey.generate()
    pub_raw = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    node_id = pub_raw.hex()

    info = {
        "node_id": node_id,
        "public_key_hex": node_id,
        "algorithm": "Ed25519",
    }
    try:
        _save_keypair(private_key, info, exclusive=True)
    except FileExistsError:
        if dsn is not None and has_identity():
            # The identity that came back is the one on record
            record_signing_key(dsn, pubkey_on_disk(_identity_dir()))
        raise
    if dsn is not None:
        record_signing_key(dsn, node_id)
    logger.info(f"Generated node identity: {node_id[:16]}...")
    return node_id


class IdentitySettling:
    """The launcher's way to the identity P2P starts on, without Tk. One
    operation at a time — a check (ensure_identity) or the owner's choice of
    a new identity (generate_identity) — and only its completion acts: a
    request while one runs is refused (False), so no second check reads the
    folder a mint is writing, and no two completions start P2P.

    `run(fn)` runs fn off the caller's thread; `ui(fn)` hands fn back to it
    (the launcher's ui_call); `closing()` says the caller quits, and a
    completion then calls nothing — no notice, no P2P start. The state is
    the caller's thread's alone. Its callbacks, there: `ready()` — an
    identity is on disk, P2P may start on it; `unborn()` — the account is
    there and its key is not yet (being made, or its making stopped);
    `missing()` — none is, while
    the database says the node had one; `unsettled(error)` — the check
    decided nothing (the database could not be read, or the check failed:
    re-raised for the thread's hook after the callback is handed back);
    `failed(error)` — the owner's new identity could not be made;
    `told(words)` — what the check mended, for the person."""

    def __init__(self, dsn, run, ui, closing, *, ready, unborn, missing, unsettled, failed,
                 told=logger.warning):
        self._dsn, self._run, self._ui, self._closing = dsn, run, ui, closing
        self._ready, self._unborn, self._missing = ready, unborn, missing
        self._unsettled, self._failed, self._told = unsettled, failed, told
        self.busy = False

    def check(self) -> bool:
        """Settle the identity; False when an operation already runs."""
        return self._begin(self._checking)

    def make_new(self) -> bool:
        """The owner's choice: a new identity; False when an operation runs."""
        return self._begin(self._making)

    def _begin(self, work) -> bool:
        if self.busy:
            return False
        self.busy = True
        self._run(work)
        return True

    def _end(self, then, *args) -> None:
        def finish():
            self.busy = False
            if not self._closing():
                then(*args)
        self._ui(finish)

    def _checking(self) -> None:
        try:
            state = ensure_identity(self._dsn(), lambda words: self._ui(lambda: self._told(words)))
        except psycopg2.Error as e:
            logger.error("The node identity could not be settled, the database neither read nor "
                         "written: %s — none made, P2P off until the next start", e)
            self._end(self._unsettled, e)
            return
        except Exception as e:
            self._end(self._unsettled, e)
            raise
        if state == "account":
            self._end(self._unborn)
            return
        if state == "missing":
            logger.warning("No node identity, and the database says this node had one (its "
                           "signing key of record, its own seals, or the key its last P2P run "
                           "held) — none made, P2P off until the owner decides")
            self._end(self._missing)
            return
        if state == "minted":
            logger.info("Node identity generated")
        self._end(self._ready)

    def _making(self) -> None:
        try:
            generate_identity(self._dsn())
        except FileExistsError as e:
            if not has_identity():
                logger.error("A new node identity could not be made: %s", e, exc_info=True)
                self._end(self._failed, e)
                return
            logger.info("An identity came back before the owner's choice of a new one was made: "
                        "it stays")
        except Exception as e:
            logger.error("A new node identity could not be made: %s", e, exc_info=True)
            self._end(self._failed, e)
            return
        else:
            logger.warning("Node identity generated on the owner's choice, over records the "
                           "identity that is gone signed")
        self._end(self._ready)


# ---------------------------------------------------------------------------
# Account identity (deterministic, portable)
# ---------------------------------------------------------------------------

# The username is embedded verbatim in the invite code (username#XXXX-…),
# in Worker KV storage keys and in email templates. Restricting it to a
# URL/CLI-safe alphabet at this boundary keeps every downstream format
# unambiguous ('#' must appear exactly once in an invite code; ':' is the
# KV key substitute for '#'). Mirrored by USERNAME_RE in worker/verify.js.
USERNAME_RE = re.compile(r"^[A-Za-z0-9_-]{3,32}$")


def validate_username(username: str) -> None:
    """Raise ValueError unless the username fits the network-wide format."""
    if not USERNAME_RE.fullmatch(username):        # `$` alone takes a trailing newline
        raise ValueError(
            "Nickname: 3-32 Latin letters, digits, '-' or '_'")


# The nickname Support speaks under (desktop/p2p/master_node.MASTER_USERNAME)
# is kept for it: no NEW account takes it, nor a name that reads as it once
# case, the separators and the ASCII look-alikes are folded — the shape rule
# above admits no other script (B-132). Support is told by its pinned key, never
# by this name; what the name alone carries is the Worker's mails ("<name>
# invites you to Sautium"). An account that holds it keeps it: signing in,
# restoring and a rotation that keeps the name are never checked. Mirrored by
# RESERVED_SKELETONS in worker/verify.js.
RESERVED_SKELETONS = frozenset({"sautium"})
_LOOKALIKES = str.maketrans("01l5", "oiis")
RESERVED_REFUSAL = ('The nickname "Sautium", and names that look like it, are kept for Sautium\'s own Support — '
                    'choose another.')


def username_skeleton(username: str) -> str:
    return username.lower().replace("-", "").replace("_", "").translate(_LOOKALIKES)


def is_reserved_username(username: str) -> bool:
    return username_skeleton(username) in RESERVED_SKELETONS


def validate_new_username(username: str) -> None:
    """validate_username, and the reservation: for a name a NEW account is
    about to take (the launcher's account step)."""
    validate_username(username)
    if is_reserved_username(username):
        raise ValueError(RESERVED_REFUSAL)


def account_password(password: str) -> str:
    """The password as every derivation and check reads it: NFKC (NIST SP
    800-63B-4 §3.1.1.2). One rule, so a launcher and a Docker node never
    derive two keys from one password typed in two Unicode forms (a "й"
    composed or not, a ligature, full-width digits)."""
    return unicodedata.normalize("NFKC", password)


def derive_seed(username: str, password: str) -> bytes:
    """The account's 32-byte Ed25519 seed: Argon2id over the nickname and the
    password — the one derivation every road calls (both runtimes, the
    restore of an identity by its pair, the master's command). Minutes, by
    design: called only from identity_birth's worker and that command."""
    if not HAS_ARGON2:
        raise RuntimeError("argon2-cffi package required for account creation")
    salt = f"{username}:sautium".encode("utf-8")
    return hash_secret_raw(
        secret=account_password(password).encode("utf-8"),
        salt=salt,
        time_cost=ARGON2_TIME_COST,
        memory_cost=ARGON2_MEMORY_COST,
        parallelism=ARGON2_PARALLELISM,
        hash_len=ARGON2_HASH_LEN,
        type=Type.ID,
    )


def make_invite_code(username: str, public_key_raw: bytes) -> str:
    """Generate invite code: username#XXXX-XXXX-XXXX (6 bytes of SHA-256)."""
    digest = hashlib.sha256(public_key_raw).digest()[:6]
    h = digest.hex().upper()
    return f"{username}#{h[:4]}-{h[4:8]}-{h[8:]}"


def key_from_seed(seed: bytes) -> "Ed25519PrivateKey":
    return Ed25519PrivateKey.from_private_bytes(seed)


def public_hex(private_key) -> str:
    return private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw).hex()


def parse_invite_code(invite_code: str) -> tuple[str, str]:
    """Parse invite code into (username, hash_part). Raises ValueError on bad format."""
    if "#" not in invite_code:
        raise ValueError(f"Invalid invite code format: {invite_code}")
    username, hash_part = invite_code.split("#", 1)
    clean = hash_part.replace("-", "")
    if len(clean) != 12:
        raise ValueError(f"Invalid invite code hash length: {hash_part}")
    return username, clean.upper()


def verify_invite_code(invite_code: str, public_key_hex: str) -> bool:
    """Verify that an invite code matches a public key."""
    try:
        username, hash_part = parse_invite_code(invite_code)
    except ValueError:
        return False
    pub_raw = bytes.fromhex(public_key_hex)
    digest = hashlib.sha256(pub_raw).digest()[:6]
    return digest.hex().upper() == hash_part


# ---------------------------------------------------------------------------
# The account file: the account before its key (SEC-S5)
# ---------------------------------------------------------------------------
# A key costs minutes to derive (ARGON2_TIME_COST), and the node must not wait
# for it: the account exists from its first second as ACCOUNT_FILENAME — its
# nickname, the hash every sign-in checks, and the random id the device token
# is derived from (backend/device_auth.current_token) — and the key follows,
# derived in the background (desktop/identity_birth). `pubkey` is null until
# the key is placed; then it binds the hash to the key it was made with. It is
# written before the key is laid, so a null one beside no key is the proof that
# this account never had one (key_never_existed): only such an account is begun
# anew without its password (begin_account_anew, since 2026-12-27).
#
# Never a member of a backup, a support bundle, a share or an export: inside
# any of them the hash would be a cheap test of the password beside a key a
# thousand times dearer. The identity file (desktop/identity_file) carries it,
# beside the key it would only be weaker than.
#
# A key in the folder with no account file was made by a Sautium before this
# one: nothing here reproduces such a key (the owner's word, SEC-S5 §15), so
# its password signs nothing in, and the node is made anew.

ACCOUNT_FILENAME = "account.json"

# A key laid beside its account and an account begun anew: each compares what
# the folder holds and writes in one step under this. One process makes a
# node's key (device_auth.births_here), and it alone begins the account anew.
_account_lock = threading.RLock()


def _hasher():
    from argon2 import PasswordHasher
    return PasswordHasher(time_cost=SIGNIN_TIME_COST, memory_cost=SIGNIN_MEMORY_COST,
                          parallelism=SIGNIN_PARALLELISM, hash_len=32, salt_len=16, type=Type.ID)


def signin_hash(password: str) -> str:
    """The sign-in hash of `password` (a PHC string: its salt, random, and
    its parameters inside)."""
    return _hasher().hash(account_password(password))


def signin_matches(phc: str, password: str) -> bool:
    """Whether `password` is the one `phc` was made from. A hash that is not
    one (a damaged file) raises argon2's InvalidHashError."""
    from argon2.exceptions import VerifyMismatchError
    try:
        return _hasher().verify(phc, account_password(password))
    except VerifyMismatchError:
        return False


def read_account(d: Path) -> Optional[dict]:
    """The account file of the identity folder `d`, None when there is none.
    A file that is not JSON raises: it is the account, and a node must not
    take it for no account and offer the setup over it."""
    try:
        text = (d / ACCOUNT_FILENAME).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    return json.loads(text)


def way_back(d: Path) -> Optional[str]:
    """What brings the key of the folder `d` back once the folder is gone
    (console_command.way_back), None where there is no key."""
    if not (d / "node_ed25519.key").exists():
        return None

    def read(name: str) -> Optional[dict]:
        try:
            value = json.loads((d / name).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}
    return console_command.way_back(read(ACCOUNT_FILENAME), read(INFO_FILENAME))


def write_account(d: Path, account: dict) -> None:
    """The account file, replaced whole, readable by the node's user alone."""
    d.mkdir(parents=True, exist_ok=True)
    write_whole(d / ACCOUNT_FILENAME, json.dumps(account, indent=2).encode("utf-8"))


def new_account(username: str, password: str, *, source: str, email: str = "",
                anonymous: bool = False) -> dict:
    """An account's file before its key: the id, the hash (none for an
    account with no password anyone knows), the key to come. `source`:
    "form" (the Web UI's setup), "wizard" (the launcher's), "console" (a
    command's random identity, identity_file.new_identity — the master's),
    "file" (an identity file's import, identity_file.place)."""
    validate_username(username)
    return {
        "v": 1,
        "account_id": secrets.token_hex(16),
        "username": username,
        "signin": None if anonymous else signin_hash(password),
        "pubkey": None,
        "source": source,
        "anonymous": anonymous,
        "email": email,
        "created_at": datetime.datetime.now(datetime.timezone.utc).replace(
            microsecond=0).isoformat().replace("+00:00", "Z"),
    }


def account_info(username: str, private_key, *, email: str = "", email_verified: bool = False,
                 anonymous: bool = False) -> dict:
    """node_info.json's account fields for `private_key`."""
    pub_raw = bytes.fromhex(public_hex(private_key))
    return {
        "node_id": pub_raw.hex(),
        "public_key_hex": pub_raw.hex(),
        "algorithm": "Ed25519",
        "username": username,
        "invite_code": make_invite_code(username, pub_raw),
        "email": email,
        "email_verified": email_verified,
        "anonymous": anonymous,
    }


class KeyExists(Exception):
    """An account is begun anew only while no key of it ever existed
    (key_never_existed): this one's is in the folder, or was."""


class AccountReplaced(Exception):
    """The account an act was for is not the folder's any more: it was begun
    anew meanwhile, or taken back (AccountGone)."""


class AccountGone(AccountReplaced):
    """The folder holds no account."""


def _held_account(d: Path, account_id: str) -> dict:
    """The folder's account, which is `account_id`'s; AccountGone,
    AccountReplaced otherwise. Under _account_lock."""
    held = read_account(d)
    if held is None:
        raise AccountGone()
    if held["account_id"] != account_id:
        raise AccountReplaced()
    return held


def key_never_existed(d: Path) -> bool:
    """Whether the folder `d` holds an account whose key has never existed:
    nothing was ever signed by it, and nobody in the network knows it. Read
    from the folder alone: its account file says no key (`pubkey` null, which
    place_account_key fills in before it lays one), and there is no key — one
    laid by an earlier version, which wrote `pubkey` after it, is a key."""
    account = read_account(d)
    return (account is not None and account.get("pubkey") is None
            and not (d / "node_ed25519.key").exists())


def begin_account_anew(d: Path, account: dict, over: str) -> None:
    """`account` in the place of the one whose id is `over` — the one the
    person was told goes, so a second form replaces no account the first just
    made (AccountReplaced) — whose key has never existed (KeyExists):
    otherwise nothing is changed. Its name, its password and its id go with
    its file, and a key still being made for it finds no account to be laid
    beside (place_account_key)."""
    with _account_lock:
        _held_account(d, over)
        if not key_never_existed(d):
            raise KeyExists()
        write_account(d, account)


def take_account_back(d: Path, account_id: str) -> bool:
    """The account `account_id`'s file gone; False, and nothing done, where
    the folder holds another, or a key of this one exists or existed: its
    password is then the only way to that key."""
    with _account_lock:
        held = read_account(d)
        if held is None or held["account_id"] != account_id or not key_never_existed(d):
            return False
        (d / ACCOUNT_FILENAME).unlink()
        return True


def place_account_key(d: Path, private_key, account: dict) -> dict:
    """The key made for `account`, into the folder `d` beside its file: laid
    only while the folder holds that very account (AccountReplaced), and
    never over a key (FileExistsError). The account file's `pubkey` first —
    a stop before the key itself leaves an account whose key was made and is
    not here, which its password makes again — then the key (place_key) and
    its info (node_info.json). An info the folder kept of this same key —
    only the key was lost — stays: it holds what the pair does not derive
    (the keys it retired, its email). Returns the info."""
    pubkey = public_hex(private_key)
    with _account_lock:
        held = _held_account(d, account["account_id"])
        if (d / "node_ed25519.key").exists():
            raise FileExistsError(str(d / "node_ed25519.key"))
        try:
            left = json.loads((d / "node_info.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            left = None
        except ValueError:
            left = {}                       # unreadable: moved aside like another identity's
        kept = left is not None and str(left.get("public_key_hex", "")).lower() == pubkey
        # The address may have been typed anew since the key was begun (correct_email)
        account = {**account, "email": held.get("email") or "", "pubkey": pubkey}
        write_account(d, account)
        try:
            place_key(d, private_key.private_bytes(
                encoding=serialization.Encoding.PEM, format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption()), keep_info=kept)
        except Exception:
            if not (d / "node_ed25519.key").exists():
                write_account(d, held)
            raise
        (d / "node_ed25519.pub").write_bytes(private_key.public_key().public_bytes(
            encoding=serialization.Encoding.PEM, format=serialization.PublicFormat.SubjectPublicKeyInfo))
        if kept:
            info = left
            logger.info("identity brought back: %s (invite %s), its info kept",
                        info.get("username"), info.get("invite_code"))
        else:
            info = account_info(account["username"], private_key, email=account["email"],
                                anonymous=bool(account.get("anonymous")))
            write_info(d, info)
            logger.info("account's key placed: %s (invite %s)", info["username"], info["invite_code"])
        for name in ("tls_cert.pem", "tls_key.pem"):     # made again, bound to this key
            (d / name).unlink(missing_ok=True)
    return info


def anonymous_account(d: Path, username: str, *, source: str, email: str = "",
                      email_verified: bool = False) -> dict:
    """An account made with no password: a random key at once (the owner's
    word, SEC-S5 §15) — nothing would ever derive it again, so a derivation
    would buy nothing. Such an identity comes back neither from memory nor
    from its pair: only from its identity file. Returns the info."""
    account = new_account(username, "", source=source, email=email, anonymous=True)
    with _account_lock:
        if (d / ACCOUNT_FILENAME).exists():
            raise FileExistsError(str(d / ACCOUNT_FILENAME))
        write_account(d, account)
        try:
            info = place_account_key(d, Ed25519PrivateKey.generate(), account)
        except Exception:
            take_account_back(d, account["account_id"])
            raise
    if email_verified:
        info["email_verified"] = True
        write_info(d, info)
    return info


def write_account_email(d: Path, email: str) -> None:
    """The address of the account in the folder `d`, where there is one, into
    its file as it is now: what an info that is lost is made again from
    (mend_info)."""
    with _account_lock:
        account = read_account(d)
        if account is not None:
            write_account(d, {**account, "email": email})


def correct_email(d: Path, email: str) -> None:
    """The address of the account in the folder `d`, typed anew in a set-up
    gone through again: its account file, and its info where its key is placed
    already (place_account_key takes it from the account file)."""
    write_account_email(d, email)
    info = d / "node_info.json"
    if info.exists():
        said = {**json.loads(info.read_text(encoding="utf-8")), "email": email, "email_verified": False}
        write_info(d, said)


def get_account_info() -> Optional[dict]:
    """Get account info or None if no account exists."""
    info_path = _identity_dir() / "node_info.json"
    if not info_path.exists():
        return None
    try:
        data = json.loads(info_path.read_text(encoding="utf-8"))
        if "username" not in data:
            return None
        return data
    except Exception:
        return None


def get_invite_code() -> Optional[str]:
    """Get the current user's invite code."""
    info = get_account_info()
    return info.get("invite_code") if info else None


# ---------------------------------------------------------------------------
# Key rotation — a new name and/or password
# ---------------------------------------------------------------------------
# The name and the password are both KDF inputs, so changing either IS a new
# key. The old identity is not discarded: its key still decrypts what friends
# who have not heard yet send to it, still signs the notice that names the
# successor, and is what a succession claim would ever be argued from.
# Everything a key owned lives in one archive directory beside the live files.

PREVIOUS_DIRNAME = "previous"
ROTATION_FILENAME = "rotation.json"
_PUBKEY_RE = re.compile(r"[0-9a-f]{64}")
# A rotation's files, whole, before any of them takes its place: the new
# identity's, and the old one's archive. Its folder is made under another name
# and renamed to this one, which is the rotation's one point of no return: a
# cut before it leaves the old identity as it was, one after it is finished by
# the next start (finish_rotation).
ROTATING_DIRNAME = "rotating"
_ARCHIVED_FILES = ("node_ed25519.key", "node_ed25519.pub", "node_info.json",
                   "birth_certificate.json", "identity_proof.json")


def _canonical_notice(payload: dict) -> bytes:
    return json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")


def parse_rotation_notice(message: bytes, old_signature: bytes,
                          new_signature: bytes) -> Optional[dict]:
    """The notice's fields, or None unless BOTH keys vouch for it: the old
    one (continuity — only its holder may name a successor) and the new one
    (possession — a stolen old key cannot point the friendship at a key its
    thief does not hold). Receivers take every field from the signed bytes,
    never from the request that carried them."""
    try:
        payload = json.loads(message.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("type") != "key_rotation":
        return None
    old_pub, new_pub = payload.get("old_public_key"), payload.get("new_public_key")
    if not (isinstance(old_pub, str) and _PUBKEY_RE.fullmatch(old_pub)
            and isinstance(new_pub, str) and _PUBKEY_RE.fullmatch(new_pub)
            and old_pub != new_pub
            and isinstance(payload.get("new_invite_code"), str)
            and len(old_signature) == 64 and len(new_signature) == 64):
        return None
    if _canonical_notice(payload) != message:
        return None
    if not verify_signature(message, old_signature, old_pub):
        return None
    if not verify_signature(message, new_signature, new_pub):
        return None
    return payload


def check_rotation_name(identity_dir: Path, username: str) -> dict:
    """The name a rotation takes: the shape, and the reservation — an
    identity that holds the reserved nickname keeps it, no other takes it.
    Asked before the new key is made (minutes) and again by the rotation.
    Returns the identity's info."""
    validate_username(username)
    old_info = json.loads((identity_dir / "node_info.json").read_text(encoding="utf-8"))
    if (is_reserved_username(username)
            and username_skeleton(username) != username_skeleton(old_info["username"])):
        raise ValueError(RESERVED_REFUSAL)
    return old_info


def _drop_unmade_rotation(d: Path) -> Path:
    """Where a rotation is made, empty: what a cut left there is of an
    identity that never was, and a copy of the one that is."""
    making = d / f"{ROTATING_DIRNAME}.new"
    if making.exists():
        shutil.rmtree(making)
    return making


def finish_rotation(d: Path) -> bool:
    """The rotation the folder `d` holds past its point of no return
    (ROTATING_DIRNAME) put in place: the old identity's archive first, then
    the new key, its info and its account, and the old key's documents gone.
    Renames alone, so a full disk stops none of it, and run again after a cut
    at any of them it goes on with what is left. True where there was one."""
    _drop_unmade_rotation(d)
    rotating = d / ROTATING_DIRNAME
    if not rotating.exists():
        return False
    previous = d / PREVIOUS_DIRNAME
    for archive in (rotating / PREVIOUS_DIRNAME).glob("*"):
        archive.rename(previous / archive.name)
    _sync_folder(previous)
    for name in ("node_ed25519.key", "node_ed25519.pub", INFO_FILENAME, ACCOUNT_FILENAME):
        if (rotating / name).exists():
            os.replace(rotating / name, d / name)
    pubkey = pubkey_on_disk(d)
    for name in (CERT_FILENAME, "identity_proof.json"):
        if (d / name).exists() and _document_key(d / name) != pubkey:
            (d / name).unlink()
    for name in ("tls_cert.pem", "tls_key.pem"):        # made again, with the new node_id in its name
        (d / name).unlink(missing_ok=True)
    _sync_folder(d)
    try:
        shutil.rmtree(rotating)
    except OSError as e:                 # nothing is left in it: the next start removes it
        logger.warning("The folder of a finished identity change could not be removed: %s", e)
    return True


def rotate_identity(identity_dir: Path, username: str, new_private, anonymous: bool,
                    signin: Optional[str]) -> dict:
    """Replace the identity in `identity_dir` with `new_private` — the key
    (username, password) derived (identity_birth), or a random one for an
    account with no password — archiving the old one under previous/; the
    account file takes the new name, key and sign-in hash (`signin`, None
    with no password), and keeps its id.

    Returns {"info": new node_info, "rotation": the signed notice}. The
    notice is written into the archive too — delivery to friends happens
    later, from the P2P layer, and may need retrying across restarts.
    Every new file and the old one's archive are written whole beside the
    identity, and take their places by renames (finish_rotation): a full
    disk or a cut before those leaves the old identity as it was, one among
    them is finished by the next start."""
    if not HAS_CRYPTO:
        raise RuntimeError("cryptography package required")
    finish_rotation(identity_dir)
    old_info = check_rotation_name(identity_dir, username)
    old_private = serialization.load_pem_private_key(
        (identity_dir / "node_ed25519.key").read_bytes(), password=None)
    old_pub = old_info["public_key_hex"].lower()

    new_pub_raw = new_private.public_key().public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw)
    new_pub = new_pub_raw.hex()
    if new_pub == old_pub:
        raise ValueError("That name and password are this identity already")
    new_invite = make_invite_code(username, new_pub_raw)
    rotated_at = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)

    message = _canonical_notice({
        "type": "key_rotation",
        "v": 1,
        "old_public_key": old_pub,
        "new_public_key": new_pub,
        "new_invite_code": new_invite,
        "rotated_at": rotated_at.isoformat().replace("+00:00", "Z"),
    })
    rotation = {
        "old_public_key": old_pub,
        "new_public_key": new_pub,
        "new_invite_code": new_invite,
        "rotated_at": rotated_at.isoformat().replace("+00:00", "Z"),
        "message": base64.b64encode(message).decode("ascii"),
        "old_signature": old_private.sign(message).hex(),
        "new_signature": new_private.sign(message).hex(),
    }

    account = read_account(identity_dir)
    making = _drop_unmade_rotation(identity_dir)
    archive = making / PREVIOUS_DIRNAME / (
        rotated_at.strftime("%Y%m%dT%H%M%SZ") + "-" + old_pub[:12])
    new_info = {
        "node_id": new_pub,
        "public_key_hex": new_pub,
        "algorithm": "Ed25519",
        "username": username,
        "invite_code": new_invite,
        # The Worker maps invite code → mailbox; a new code is unmapped until
        # the owner verifies again — from the new key, which is what makes the
        # notary name the old one as predecessor.
        "email": old_info.get("email", ""),
        "email_verified": False,
        "anonymous": anonymous,
        "previous": old_info.get("previous", []) + [{
            "public_key_hex": old_pub,
            "username": old_info.get("username", ""),
            "invite_code": old_info.get("invite_code", ""),
            "retired_at": rotation["rotated_at"],
            "dir": archive.name,
        }],
    }
    try:
        archive.mkdir(parents=True)
        write_whole(archive / ROTATION_FILENAME, json.dumps(rotation, indent=2).encode("utf-8"), mode=0o644)
        for name in _ARCHIVED_FILES:
            path = identity_dir / name
            if path.exists():
                write_whole(archive / name, path.read_bytes(), mode=stat.S_IMODE(path.stat().st_mode))
        _save_keypair(new_private, new_info, making)
        write_account(making, {**account, "username": username, "signin": signin,
                               "pubkey": new_pub, "anonymous": anonymous})
        for folder in (archive, archive.parent, making):
            _sync_folder(folder)
        (identity_dir / PREVIOUS_DIRNAME).mkdir(exist_ok=True)      # here, where a full disk may still refuse
        making.rename(identity_dir / ROTATING_DIRNAME)
    except BaseException:
        shutil.rmtree(making, ignore_errors=True)       # what stays is swept by the next start
        raise
    _sync_folder(identity_dir)
    finish_rotation(identity_dir)
    logger.info("Identity rotated: %s… → %s… (%s)", old_pub[:16], new_pub[:16], username)
    return {"info": new_info, "rotation": rotation}


def previous_identities(identity_dir: Optional[Path] = None) -> list:
    """The retired identities recorded in node_info.json, oldest first."""
    info_path = (identity_dir or _identity_dir()) / "node_info.json"
    if not info_path.exists():
        return []
    try:
        return list(json.loads(info_path.read_text(encoding="utf-8")).get("previous", []))
    except (OSError, ValueError):
        return []


def load_previous_seeds(identity_dir: Optional[Path] = None) -> list:
    """Raw Ed25519 seeds of every archived key, newest first — what a
    message encrypted to a retired key is still opened with."""
    d = identity_dir or _identity_dir()
    seeds = []
    for entry in reversed(previous_identities(d)):
        key_path = d / PREVIOUS_DIRNAME / entry["dir"] / "node_ed25519.key"
        if not key_path.exists():
            continue
        key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
        seeds.append(key.private_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PrivateFormat.Raw,
            encryption_algorithm=serialization.NoEncryption()))
    return seeds


def rotation_record(old_public_key_hex: str,
                    identity_dir: Optional[Path] = None) -> Optional[dict]:
    """The signed notice that retired `old_public_key_hex`, if this node
    holds it."""
    d = identity_dir or _identity_dir()
    for entry in previous_identities(d):
        if entry["public_key_hex"] != old_public_key_hex.lower():
            continue
        path = d / PREVIOUS_DIRNAME / entry["dir"] / ROTATION_FILENAME
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    return None


# ---------------------------------------------------------------------------
# Common functions (work with both identity types)
# ---------------------------------------------------------------------------

def get_node_id() -> Optional[str]:
    """Read the node_id from node_info.json, or None if not present."""
    info_path = _identity_dir() / "node_info.json"
    if not info_path.exists():
        return None
    try:
        data = json.loads(info_path.read_text(encoding="utf-8"))
        return data.get("node_id")
    except Exception as e:
        logger.warning(f"Failed to read node_info.json: {e}")
        return None


def _load_private_key() -> "Ed25519PrivateKey":
    """Load the private key from disk."""
    if not HAS_CRYPTO:
        raise RuntimeError("cryptography package required")
    priv_pem = (_identity_dir() / "node_ed25519.key").read_bytes()
    return serialization.load_pem_private_key(priv_pem, password=None)


def get_private_key_raw() -> bytes:
    """Get 32-byte raw Ed25519 private key (seed) for NaCl operations."""
    key = _load_private_key()
    return key.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )


def sign_message(message: bytes) -> bytes:
    """Sign a message with the node's private key. Returns raw signature bytes."""
    key = _load_private_key()
    return key.sign(message)


def verify_signature(message: bytes, signature: bytes, pubkey_hex: str) -> bool:
    """Whether `signature` is the Ed25519 signature of `pubkey_hex` over
    `message` — the one verify of every node path: records, grants,
    rotation notices, handshakes, receipts, vouchers, the peer surface's
    request signatures and its TLS binding, certificates, warrants, quotes.

    libsodium's, which refuses a small-order key and one not in its
    canonical form: OpenSSL (and WebCrypto) take the identity point's key
    with the signature 01 00…00 | 00…00 for ANY message — a key anyone can
    sign for (SEC-P2P3 B-B10, BACKLOG B-56). False, never a raise, for a
    key or a signature that is not one."""
    from nacl.exceptions import BadSignatureError
    from nacl.signing import VerifyKey
    # Without a signature PyNaCl reads the message's first 64 bytes as one.
    if not isinstance(signature, (bytes, bytearray, memoryview)) or len(signature) != 64:
        return False
    try:
        key = VerifyKey(bytes.fromhex(pubkey_hex))
    except (ValueError, TypeError):
        return False
    try:
        key.verify(message, bytes(signature))
        return True
    except BadSignatureError:
        return False


# ---------------------------------------------------------------------------
# TLS certificate (self-signed, for P2P HTTPS transport)
# ---------------------------------------------------------------------------

def ensure_tls_cert() -> tuple[Path, Path]:
    """
    Generate the peer-surface TLS certificate if missing or unbound.

    Uses ECDSA P-256 for broad TLS compatibility. When the node has an
    identity, the cert carries the channel binding (peer_auth.py: the node
    pubkey plus its Ed25519 signature over the TLS key's SPKI) — that is
    what lets peers pin the channel to this node instead of running
    CERT_NONE blind. An existing cert whose binding is absent or belongs
    to a previous identity is regenerated.

    Returns: (cert_path, key_path)
    """
    if not HAS_CRYPTO:
        raise RuntimeError("cryptography package required")

    from desktop.p2p import peer_auth

    d = _identity_dir()
    cert_path = d / "tls_cert.pem"
    key_path = d / "tls_key.pem"
    node_id = get_node_id()

    if cert_path.exists() and key_path.exists():
        if node_id is None:
            return cert_path, key_path
        try:
            from cryptography import x509
            der = x509.load_pem_x509_certificate(
                cert_path.read_bytes()).public_bytes(
                serialization.Encoding.DER)
        except Exception:
            der = b""
        if peer_auth.tls_bound_pubkey(der) == node_id.lower():
            return cert_path, key_path
        logger.info("Peer TLS cert has no binding for the current identity "
                    "— regenerating")

    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography import x509
    from cryptography.x509.oid import NameOID
    from cryptography.hazmat.primitives import hashes

    tls_key = ec.generate_private_key(ec.SECP256R1())

    subject = issuer = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, node_id or "sautium-node"),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Sautium"),
    ])

    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(tls_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.datetime.utcnow())
        .not_valid_after(
            datetime.datetime.utcnow() + datetime.timedelta(days=3650)
        )
    )
    if node_id is not None:
        spki = tls_key.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo)
        builder = builder.add_extension(
            x509.UnrecognizedExtension(
                x509.ObjectIdentifier(peer_auth.TLS_BINDING_OID),
                peer_auth.tls_binding_value(sign_message, node_id, spki)),
            critical=False)
    cert = builder.sign(tls_key, hashes.SHA256())

    key_pem = tls_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)

    key_path.write_bytes(key_pem)
    try:
        os.chmod(key_path, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass
    cert_path.write_bytes(cert_pem)

    logger.info(f"Generated TLS certificate (CN={(node_id or 'sautium-node')[:16]}..., "
                f"bound={node_id is not None})")
    return cert_path, key_path


def get_server_ssl_context() -> ssl.SSLContext:
    """Create SSL context for the P2P sync server (HTTPS)."""
    cert_path, key_path = ensure_tls_cert()
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(cert_path), str(key_path))
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx
