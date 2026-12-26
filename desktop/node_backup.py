"""Node backup — format v2 (`.sbk`) and the database drivers around it.

Product A of docs/design/BACKUP.md: one encrypted container holding a
`pg_dump` of the node's own data (the MusicBrainz layer rides along as empty
tables) and the identity documents. Shared by the launcher (restore flow,
`desktop/restore.py`) and the backend (`backend/backup.py`: the job behind
Settings > Library > Backup, and the `python -m backup` CLI in the container)
the way `db_init` is: one implementation, imported by both.

The file
    magic "SAUTIUM-BACKUP\\0" · version u16 · header length u32 · header JSON
    then chunk frames: [ciphertext length u32][ciphertext] until EOF.

Keys (v2, since 2026-11-26, SEC-S5). KEK = HKDF-SHA256(ikm = the identity's
32-byte Ed25519 seed, salt "", info "sautium-backup:v2:kek:" || the raw
public key): nothing is typed to make or open a backup. The node that holds
the key opens its own backups, and those of the keys it retired and keeps
in its archive (`previous/`); another machine opens one once that identity
is brought there first — its identity file, or the account made again with
the same nickname and password. The price: whoever holds the seed opens
every backup of that key. The encryption guards the copy that leaves the
machine, not the machine — the disk that holds the seed holds the database
too. The KEK only wraps a random per-file data key (envelope): the key is
deterministic, the ciphertext never is, and a second recipient (a printed
recovery key, later) is one more wrapped copy in the header list. A file of
format v1 (its KEK Argon2id over the account's password) is refused with
words: this version makes no such key.

Chunks. XChaCha20-Poly1305 (libsodium's IETF AEAD through PyNaCl) with a
24-byte nonce = random 16-byte prefix || chunk counter (u64), unique by
construction under a per-file key, and the sha256 of the header bytes as
associated data on EVERY chunk — a header edited after the fact fails the
first chunk before anything inside is trusted. The design doc named
SecretBox; it has no associated-data slot, which is the whole reason for
this AEAD. The reader keeps its own counter, so a reordered, duplicated or
dropped chunk fails authentication; a file cut short fails as "truncated"
because the END record is authenticated plaintext the reader insists on.

Members. Each chunk's plaintext is one record: [type u8][payload] —
MEMBER_START {name}, DATA bytes (up to chunk_size), MEMBER_END {size,
sha256}, END. That replaces the tar the design sketched: a tar header
carries the member size up front, and pg_dump's size is unknown until it
exits, so a tar would have needed a plaintext spool — exactly what "never a
plaintext temp file" forbids. Member order: manifest.json first (so inspect
and every pre-check read one small chunk), db.dump, identity/<file>...

Never inside: the private Ed25519 seed (the key that opens the file cannot
travel inside it — `node_ed25519.key` is excluded at every level, the
rotation archive's copies included), the account file (`account.json`: its
sign-in hash would be a cheap test of the password), the node's `.api_secret`
(a restore keeps the node's own), TLS material (re-generated), the `mb_*`
and `lb_*` table DATA (re-loadable from the MusicBrainz / ListenBrainz dumps
or their P2P slices, the slices' ledgers with them; the schema is dumped so
the restored database is complete) — but for the bindings MusicBrainz's
answers refuted, the node's own verdict, and the vocal attribute tree the
migrations write (RIDING_TABLES).

A restore says what it did not bring and fits the database to the machine
it lands on (fit_to_machine): the dump markers go, and onto another
machine the settings that describe a machine stay as that machine has them.
"""
import errno
import hashlib
import json
import logging
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import closing, nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, ContextManager, Dict, Iterable, Iterator, List, NamedTuple, Optional, Tuple

import psycopg2
import psycopg2.extensions
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from psycopg2 import sql

from desktop.config_manager import write_whole
from desktop.node_identity import (PREVIOUS_DIRNAME, ROTATION_FILENAME, load_previous_seeds,
                                   read_account, write_identity_document, write_info)

logger = logging.getLogger(__name__)

MAGIC = b"SAUTIUM-BACKUP\0"
FORMAT_VERSION = 2
FILE_SUFFIX = ".sbk"
PART_SUFFIX = ".sbk.part"
CHUNK_SIZE = 16 * 1024 * 1024
HEADER_MAX = 64 * 1024
CONTROL_MAX = 64 * 1024
KEY_LEN = 32
TAG_LEN = 16
NONCE_PREFIX_LEN = 16
NONCE_LEN = 24
KEK_INFO = b"sautium-backup:v2:kek:"
WRAP_AAD = b"sautium-backup:v2:wrap:"
WRAP_KIND = "seed"
SEED_LEN = 32
_PUBKEY = re.compile(r"[0-9a-f]{64}")

# SEC-S5 §13
OLDER_FORMAT = ("This backup was made by an older Sautium, whose backups were opened with a key "
                "this version no longer makes. Make a new backup from the node itself; keep this "
                "file only as a copy of what it held.")

REC_END = 0
REC_MEMBER_START = 1
REC_DATA = 2
REC_MEMBER_END = 3

MANIFEST_MEMBER = "manifest.json"
DB_MEMBER = "db.dump"
IDENTITY_PREFIX = "identity/"

# What an identity member may name — one rule for the writer and both
# readers (restore, merge), on every platform: a file of the identity
# folder, or of a retired identity's archive (`previous/<rotated at>-<key
# prefix>/`, desktop.node_identity.rotate), these exact strings and nothing
# else. Never a key, TLS material, the account file or `.api_secret`
# (module doc), and so never a name another platform's path rules would
# read as somewhere else.
IDENTITY_FILES = frozenset({"node_info.json", "birth_certificate.json",
                            "identity_proof.json"})
# The identity documents, written by node_identity.write_identity_document alone
DOCUMENT_FILES = frozenset({"birth_certificate.json", "identity_proof.json"})
ARCHIVE_FILES = frozenset({"node_info.json", "birth_certificate.json",
                           "identity_proof.json", ROTATION_FILENAME})
ARCHIVE_DIR = re.compile(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{12}")
# The MusicBrainz and ListenBrainz layers stay out (their dumps and the
# network make them again), the slices' ledgers and blobs with them: a
# ledger over tables that came back empty would keep every name it holds
# closed against rows that are gone. Two tables of the prefix ride: the
# node's own verdict, which neither re-makes — a binding MusicBrainz's
# answers refuted (without it a slice still carrying the claim binds it
# again) — and the vocal attribute tree, which the migrations alone write (no dump
# load nor slice brings it, and a restore runs no migration again). The files
# a scan left out (backend/left_out.py) are out too: a scan names them again.
EXCLUDED_TABLE_LIKES = ["mb\\_%", "lb\\_%", "library\\_left\\_out"]
RIDING_TABLES = ["mb_refuted_bindings", "mb_link_attribute_type"]
# What a dump's load fills beside its tables (mb_dump_load, lb_dump_load): no
# backup reads, locks or carries one, for the load makes and drops them as it
# goes, and one a cut load left is nobody's
WORKING_TABLE_LIKES = ["mb\\_%\\_loading", "lb\\_stage\\_%", "lb\\_%\\_new"]
# What a restore says of what did not come: a dump's completion marker
# (its loader's), and the ledgers of the slices a node without it took
DUMP_MARKERS = {"musicbrainz.db_version": "MusicBrainz", "listenbrainz.db_version": "ListenBrainz"}
# A load of a dump under way when the backup was made: its tables are not here
DUMP_LOADING = ("musicbrainz.load_under_way", "listenbrainz.load_under_way")
# ...and the version whose archive was no good on this machine (dump_common.refusing)
DUMP_REFUSED = ("musicbrainz.dump_refused", "listenbrainz.dump_refused")
# ...and a download asked for there that no job had begun (dump_job._wished)
DUMP_WISHED = ("musicbrainz.dump_wished", "listenbrainz.dump_wished")
# ...and one that was cancelled there (dump_job.DumpJob.cancel)
DUMP_STOPPED = ("musicbrainz.dump_stopped", "listenbrainz.dump_stopped")
SLICE_LEDGERS = {"mb_slice_fetches": "musicbrainz.db_version",
                 "lb_slice_fetches": "listenbrainz.db_version"}
MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"

# Settings that describe the machine, not the person: what it computes, the
# output and the HQPlayer it plays to, whether it holds a dump, what it
# measured of itself. A restore onto another machine leaves them as that
# machine has them (fit_to_machine); onto the same machine, as backed up.
# Every key of the backend's _DEFAULTS is in this set or in PERSON_SETTINGS
# (tests/test_restore_fit.py holds it so); a key past _DEFAULTS is named
# where it is written elsewhere (a node's records of itself here, the
# scrobbling switch there).
MACHINE_SETTINGS = frozenset({
    "compute.models", "compute.models_kept", "enrichment.reanalyze_imported", "enrichment.instruments",
    "enrichment.reread",
    # Whether this box keeps quiet hours — a bedroom Pi, an office desktop
    # (QUIET-PI-1) —, and the hours as its backend resolved them
    "quiet.enabled", "quiet.kept",
    "hqplayer.host", "hqplayer.port",
    "output.type", "output.local_device", "output.local_exclusive", "output.dlna_renderer",
    "output.dlna_pinned", "output.stream_quality",
    "musicbrainz.auto_update", "listenbrainz.auto_update",
    "node.birth_preset", "guidance.audio_output_seen", "guidance.this_node_seen",
    "guidance.hqp_library_seen",
    "p2p.load", "p2p.reachability", "p2p.reachability_checked_at", "p2p.reachability_detail",
    "support.agent_state.claude", "support.agent_state.codex",
    "update.offered_since", "guidance.update_seen",
    # No room for peers' records on this machine's disk (desktop/p2p/intake)
    "intake.no_room",
})
# The person's choices and the node's history, which travel with the node
# (with every key no class names: the node's own records, its accounts)
PERSON_SETTINGS = frozenset({
    "sync.p2p_enabled", "sync.pass_on", "sync.auto_interval_min", "sync.announce_limit",
    "sync.carry_limit", "sync.last_at", "sync.last_items_received",
    "enrichment.background_enabled", "p2p.relay_enabled", "p2p.identity", "p2p.gate_mode",
    # What LRCLIB sees of the person's library (LYRICS-2), not what the
    # machine computes
    "enrichment.lyrics_whole_library",
    # How long the background waits after the music: the person's patience
    # with a pause, his word (B-417)
    "enrichment.after_music_min",
    "discovery.phantom_layer", "radio.streamed",
    # where music beyond his library shows (routers.settings.PHANTOM_PLACES)
    "phantoms.favourite_artists", "phantoms.recommendations", "phantoms.similar_tracks",
    "phantoms.similar_artists", "phantoms.missing_albums", "phantoms.popular_tracks",
    "phantoms.similar_albums", "phantoms.genre_artists", "phantoms.discovery", "phantoms.assistant",
    "ai.provider", "ai.model", "ai.api_key", "ai.canonization_enabled",
    "albums.sort", "ui.language",
    "support.diagnostics_enabled", "support.last_report_at", "support.last_bundle_at",
    "musicbrainz.last_update_at", "listenbrainz.last_update_at",
    "musicbrainz.last_check", "listenbrainz.last_check",
    # The night's window: when the person does not use the node, in their
    # time zone — their use, not the machine's (DUMP-NIGHT-1)
    "dumps.window_start", "dumps.window_hours", "dumps.window_zone",
    # The quiet hours themselves: when the person sleeps (QUIET-PI-1)
    "quiet.window_start", "quiet.window_hours", "quiet.window_zone",
    "lastfm.scrobbling_enabled", "lastfm.now_playing", "listenbrainz.submit",
    # shown where those accounts connect: the person was, on whichever machine
    "guidance.listening_accounts_seen",
})
# The migration step that applies this machine's birth preset (db_migrate):
# it follows the machine like the settings it writes
BIRTH_PRESET_STEP = "birth_preset_v1"
MACHINE_FILE = "machine.json"
# The names every machine gives itself: an HQPlayer registered at one of them
# is the HQPlayer of whichever machine reads the row. A LAN address names
# the same box from every machine on the LAN, so it stays.
_HERE_HOSTS_SQL = ("(lower(host) IN ('localhost', 'host.docker.internal', 'gateway.docker.internal', "
                   "'host.containers.internal', '::1', '[::1]', '0.0.0.0') "
                   "OR host LIKE '127.%%' OR lower(host) LIKE '::ffff:127.%%')")
# What tells one HQPlayer from another at such a name: what it calls itself
# and the hardware it runs on (hqp_library.note_info records it for an
# HQPlayer on the node's own machine)
_HQP_SAME = ("hqp_name", "product", "host_cpu", "host_cores", "host_gpu")
READ_BLOCK = 1024 * 1024
PG_PRIORITY_NICE = 10

ProgressFn = Callable[..., None]


class BackupError(Exception):
    """Anything that stops a backup or a restore; the message is for the user."""


class Tampered(BackupError):
    """Authentication failed, or the stream is truncated / reordered."""


class Refused(BackupError):
    """A pre-check said no: an older or newer format, a newer schema, an
    existing database, another identity's backup, no key here to open one."""


class RestoreAtWork(Refused):
    """Another restore of the same database is under way (hold_restore)."""


class Cancelled(BackupError):
    pass


class CancelToken:
    """A Cancel, asked for on any thread: the flag a job looks at between its
    steps, and the calls that end the step it waits in."""

    def __init__(self):
        self.event = threading.Event()
        self._lock = threading.Lock()
        self._ends: List[Callable[[], None]] = []

    def request(self) -> None:
        with self._lock:
            self.event.set()
            for end in self._ends:
                end()

    def add(self, end: Callable[[], None]) -> None:
        """`end()` is called at the Cancel, now where it came before. It says
        its own failure and raises none."""
        with self._lock:
            self._ends.append(end)
            if self.event.is_set():
                end()

    def remove(self, end: Callable[[], None]) -> None:
        """No call of `end` runs once this returns: what it would end may bear
        another's number by then."""
        with self._lock:
            self._ends.remove(end)


# ---------------------------------------------------------------------------
# A backup and whoever changes a table's place
# ---------------------------------------------------------------------------

# A DROP, a RENAME, a TRUNCATE, an ALTER wants a table to itself, and pg_dump
# holds a read lock on every table to its end: asked beside a backup, such a
# statement waits as long as the backup runs — an evening, with the music on —
# and everyone who comes to read the table waits behind it (B-645). So the two
# never meet at a table: a backup holds this key shared from before its
# snapshot to its end, and who changes a table's place takes it alone, the
# first of its transaction, with no table asked for yet (take_tables). A key of
# its own beside the making's (backup.MAKING_LOCK_KEY), which says that a
# backup is being made and refuses a second one: a load is neither.
TABLES_LOCK_KEY = 0x53425442          # "SBTB"
BACKUP_WAIT = "Waiting for the backup to finish"


def try_tables(cur) -> bool:
    """The tables taken as take_tables does it, or False at once: for who
    refuses rather than waits."""
    cur.execute("SELECT pg_try_advisory_xact_lock(%s)", (TABLES_LOCK_KEY,))
    return cur.fetchone()[0]


def backup_under_way(cur) -> bool:
    """Whether a backup is why try_tables said no: the key held shared."""
    cur.execute("""SELECT EXISTS (SELECT 1 FROM pg_locks
                                   WHERE locktype = 'advisory' AND granted AND mode = 'ShareLock' AND objsubid = 1
                                     AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
                                     AND classid = 0 AND objid = %s)""", (TABLES_LOCK_KEY,))
    return cur.fetchone()[0]


def take_tables(cur, waiting: Callable[[], ContextManager] = nullcontext) -> None:
    """The tables taken to change the place of some, until the transaction
    ends: its first statement, for what it held before would be waited for as
    long as the backup runs. The wait, where there is one, is inside
    `waiting()`."""
    if not try_tables(cur):
        with waiting():
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (TABLES_LOCK_KEY,))


# ---------------------------------------------------------------------------
# The key: the identity's seed
# ---------------------------------------------------------------------------

def seed_of(private_key) -> bytes:
    """The raw 32-byte seed of an Ed25519 private key."""
    return private_key.private_bytes(encoding=serialization.Encoding.Raw,
                                     format=serialization.PrivateFormat.Raw,
                                     encryption_algorithm=serialization.NoEncryption())


def _public_raw(seed: bytes) -> bytes:
    return Ed25519PrivateKey.from_private_bytes(seed).public_key().public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw)


def seed_pubkey(seed: bytes) -> str:
    """The public key (lower-case hex) of the identity seed `seed`."""
    return _public_raw(seed).hex()


def backup_kek(seed: bytes) -> bytes:
    """The key that wraps a backup's data key: HKDF over the identity's seed,
    its context naming the format and binding the key's public half."""
    return HKDF(algorithm=hashes.SHA256(), length=KEY_LEN, salt=b"",
                info=KEK_INFO + _public_raw(seed)).derive(seed)


def live_seed(private_key, identity_dir: Optional[Path], *, to: str) -> bytes:
    """The seed of `private_key`, the node's live key — Refused, in words,
    while there is none: the account's key still being made (its account
    file is there), or no identity at all. `to` names the act the words
    end with ("back up", "restore", "merge", "open the backup")."""
    if private_key is not None:
        return seed_of(private_key)
    if identity_dir is not None and read_account(identity_dir) is not None:
        raise Refused(f"This node's key is still being made — {to} once it is ready.")
    raise Refused("This node has no identity yet. Bring it here first — import its identity "
                  "file, or create the account with the same nickname and password — then "
                  f"{to}.")


def seeds_held(private_key, identity_dir: Optional[Path], *, to: str) -> List[bytes]:
    """Every seed a backup of this node opens with: the live key's
    (live_seed), then each retired key's its archive keeps, newest first."""
    seeds = [live_seed(private_key, identity_dir, to=to)]
    if identity_dir is not None:
        seeds += load_previous_seeds(identity_dir)
    return seeds


def another_identity(node: dict) -> str:
    return (f"This backup is another identity's ({node.get('username') or '?'}, key "
            f"{str(node.get('pubkey') or '')[:12]}…), and this node holds no key of it. Bring "
            "that identity here first — import its identity file, or create the account with "
            "the same nickname and password — then open the backup on it.")


def _aead():
    from nacl import bindings
    return (bindings.crypto_aead_xchacha20poly1305_ietf_encrypt,
            bindings.crypto_aead_xchacha20poly1305_ietf_decrypt)


def _wrap_aad(node: dict) -> bytes:
    return WRAP_AAD + node["username"].encode("utf-8") + node["pubkey"].encode("ascii")


def _canonical(obj) -> bytes:
    return json.dumps(obj, separators=(",", ":"), sort_keys=True).encode("utf-8")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Writer
# ---------------------------------------------------------------------------

class BackupWriter:
    """Streams members into an open binary file, its data key wrapped under
    `seed`'s KEK (backup_kek); the header names the seed's public key."""

    def __init__(self, fp, *, seed: bytes, username: str, chunk_size: int = CHUNK_SIZE,
                 created_at: Optional[str] = None):
        self._fp = fp
        self._encrypt, _ = _aead()
        self._chunk_size = chunk_size
        self._key = os.urandom(KEY_LEN)
        self._prefix = os.urandom(NONCE_PREFIX_LEN)
        self._counter = 0
        self._file_hash = hashlib.sha256()
        self._members: List[dict] = []
        self._member: Optional[dict] = None
        self._buf = bytearray()
        self.plaintext_bytes = 0
        self.file_bytes = 0
        node = {"pubkey": seed_pubkey(seed), "username": username}
        wrap_nonce = os.urandom(NONCE_LEN)
        wrapped = self._encrypt(self._key, _wrap_aad(node), wrap_nonce, backup_kek(seed))
        self.header = {
            "wrapped_keys": [{"kind": WRAP_KIND, "nonce": wrap_nonce.hex(),
                              "box": wrapped.hex()}],
            "chunk_size": chunk_size,
            "nonce_prefix": self._prefix.hex(),
            "node": node,
            "created_at": created_at or _now_iso(),
        }
        header_bytes = encode_header(self.header)
        self._aad = hashlib.sha256(header_bytes).digest()
        self._write(header_bytes)

    def _write(self, data: bytes) -> None:
        self._fp.write(data)
        self._file_hash.update(data)
        self.file_bytes += len(data)

    def _record(self, rec_type: int, payload: bytes) -> None:
        # Control records (member start/end, END) are small JSON; a data
        # record is at most one chunk. The reader bounds its allocation by
        # the same two numbers.
        if rec_type != REC_DATA and len(payload) > CONTROL_MAX:
            raise BackupError("control record too large")
        nonce = self._prefix + self._counter.to_bytes(8, "big")
        ct = self._encrypt(bytes([rec_type]) + payload, self._aad, nonce, self._key)
        self._counter += 1
        self._write(struct.pack(">I", len(ct)) + ct)

    def start_member(self, name: str) -> None:
        if self._member is not None:
            raise BackupError(f"member {self._member['name']} still open")
        self._member = {"name": name, "size": 0, "sha256": hashlib.sha256()}
        self._record(REC_MEMBER_START, _canonical({"name": name}))

    def write(self, data: bytes) -> None:
        if self._member is None:
            raise BackupError("write outside a member")
        self._member["size"] += len(data)
        self._member["sha256"].update(data)
        self.plaintext_bytes += len(data)
        self._buf += data
        while len(self._buf) >= self._chunk_size:
            self._record(REC_DATA, bytes(self._buf[:self._chunk_size]))
            del self._buf[:self._chunk_size]

    def end_member(self) -> dict:
        m = self._member
        if m is None:
            raise BackupError("no member open")
        if self._buf:
            self._record(REC_DATA, bytes(self._buf))
            self._buf.clear()
        done = {"name": m["name"], "size": m["size"], "sha256": m["sha256"].hexdigest()}
        self._record(REC_MEMBER_END, _canonical({"size": done["size"], "sha256": done["sha256"]}))
        self._members.append(done)
        self._member = None
        return done

    def add_member(self, name: str, data: bytes) -> dict:
        self.start_member(name)
        self.write(data)
        return self.end_member()

    def finish(self) -> dict:
        if self._member is not None:
            raise BackupError(f"member {self._member['name']} still open")
        self._record(REC_END, _canonical({"members": [m["name"] for m in self._members]}))
        self._fp.flush()
        return {"members": list(self._members), "sha256": self._file_hash.hexdigest(),
                "size": self.file_bytes}


def encode_header(header: dict) -> bytes:
    body = _canonical(header)
    return MAGIC + struct.pack(">HI", FORMAT_VERSION, len(body)) + body


# ---------------------------------------------------------------------------
# Reader
# ---------------------------------------------------------------------------

def read_header(fp) -> Tuple[dict, bytes]:
    """(header dict, raw header bytes). Validates the shape; no key."""
    lead = fp.read(len(MAGIC) + 6)
    if len(lead) < len(MAGIC) + 6 or lead[:len(MAGIC)] != MAGIC:
        raise BackupError("not a Sautium backup file")
    version, length = struct.unpack(">HI", lead[len(MAGIC):])
    if version == 1:
        raise Refused(OLDER_FORMAT)
    if version != FORMAT_VERSION:
        raise Refused(f"backup format v{version} — this Sautium reads v{FORMAT_VERSION}; update first")
    if length > HEADER_MAX:
        raise Tampered("header length out of range")
    body = fp.read(length)
    if len(body) != length:
        raise Tampered("truncated header")
    try:
        header = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise Tampered("header is not JSON")
    try:
        node = header["node"]
        ok = (isinstance(node["username"], str) and isinstance(node["pubkey"], str)
              and _PUBKEY.fullmatch(node["pubkey"]) is not None
              and isinstance(header["wrapped_keys"], list) and header["wrapped_keys"]
              and isinstance(header["chunk_size"], int) and 0 < header["chunk_size"] <= CHUNK_SIZE
              and len(bytes.fromhex(header["nonce_prefix"])) == NONCE_PREFIX_LEN)
    except (KeyError, TypeError, ValueError):
        ok = False
    if not ok:
        raise Tampered("malformed header")
    return header, lead + body


class _Member:
    def __init__(self, name: str, records: Iterator[Tuple[int, bytes]]):
        self.name = name
        self._records = records
        self._hash = hashlib.sha256()
        self.size = 0
        self.sha256: Optional[str] = None
        self.done = False

    def chunks(self) -> Iterator[bytes]:
        if self.done:
            return
        for rec_type, payload in self._records:
            if rec_type == REC_DATA:
                self.size += len(payload)
                self._hash.update(payload)
                yield payload
            elif rec_type == REC_MEMBER_END:
                end = json.loads(payload)
                if end.get("size") != self.size or end.get("sha256") != self._hash.hexdigest():
                    raise Tampered(f"member {self.name}: content does not match its digest")
                self.sha256 = end["sha256"]
                self.done = True
                return
            else:
                raise Tampered(f"member {self.name}: unexpected record {rec_type}")
        raise Tampered(f"member {self.name}: truncated")

    def read(self) -> bytes:
        return b"".join(self.chunks())

    def drain(self) -> None:
        for _ in self.chunks():
            pass


class BackupReader:
    """Sequential reader. `unlock_with_seeds` needs a seed of the key the
    header names; then `members()` yields each member once, in file order —
    a consumer that skips one gets it drained (and verified) before the next
    arrives."""

    def __init__(self, fp):
        self._fp = fp
        _, self._decrypt = _aead()
        self.header, header_bytes = read_header(fp)
        self._aad = hashlib.sha256(header_bytes).digest()
        self._prefix = bytes.fromhex(self.header["nonce_prefix"])
        self._chunk_size = int(self.header["chunk_size"])
        self._key: Optional[bytes] = None
        self._counter = 0
        self._ended = False
        self.bytes_read = len(header_bytes)

    @property
    def node(self) -> dict:
        return self.header["node"]

    @property
    def created_at(self) -> str:
        return self.header.get("created_at", "")

    def unlock_with_seeds(self, seeds: Iterable[bytes]) -> None:
        """Unwrap the data key with the seed, among `seeds` (the node's live
        key's and its retired keys'), whose public key the header names. The
        keys are matched before any unwrap, so a backup of another identity
        is said as such (Refused), never as a damaged file; the right seed
        that fails to unwrap is a damaged or forged header (Tampered)."""
        from nacl.exceptions import CryptoError
        seed = next((s for s in seeds if seed_pubkey(s) == self.node["pubkey"]), None)
        if seed is None:
            raise Refused(another_identity(self.node))
        kek = backup_kek(seed)
        aad = _wrap_aad(self.node)
        for entry in self.header["wrapped_keys"]:
            if entry.get("kind") != WRAP_KIND:
                continue
            try:
                key = self._decrypt(bytes.fromhex(entry["box"]), aad,
                                    bytes.fromhex(entry["nonce"]), kek)
            except (CryptoError, ValueError, KeyError):
                continue
            if len(key) == KEY_LEN:
                self._key = key
                return
        raise Tampered("the key the backup names does not open it: its header is damaged")

    def records(self) -> Iterator[Tuple[int, bytes]]:
        from nacl.exceptions import CryptoError
        if self._key is None:
            raise BackupError("unlock first")
        max_ct = 1 + max(self._chunk_size, CONTROL_MAX) + TAG_LEN
        while True:
            head = self._fp.read(4)
            if not head:
                raise Tampered("truncated: the stream ends before its END record")
            if len(head) != 4:
                raise Tampered("truncated chunk length")
            (length,) = struct.unpack(">I", head)
            if length > max_ct or length < 1 + TAG_LEN:
                raise Tampered("chunk length out of range")
            ct = self._fp.read(length)
            if len(ct) != length:
                raise Tampered("truncated chunk")
            self.bytes_read += 4 + length
            nonce = self._prefix + self._counter.to_bytes(8, "big")
            try:
                pt = self._decrypt(ct, self._aad, nonce, self._key)
            except CryptoError:
                raise Tampered(f"chunk {self._counter} failed authentication "
                               "(damaged, reordered, or the header was altered)")
            self._counter += 1
            rec_type, payload = pt[0], pt[1:]
            if rec_type == REC_END:
                if self._fp.read(1):
                    raise Tampered("data after the END record")
                self._ended = True
                return
            yield rec_type, payload

    def members(self) -> Iterator[_Member]:
        if self._ended:
            return
        records = self.records()
        for rec_type, payload in records:
            if rec_type != REC_MEMBER_START:
                raise Tampered(f"expected a member start, got record {rec_type}")
            member = _Member(json.loads(payload)["name"], records)
            yield member
            member.drain()

    def read_manifest(self) -> dict:
        """The first member, parsed. Leaves the reader on the second."""
        self._members_iter = self.members()
        first = next(self._members_iter, None)
        if first is None or first.name != MANIFEST_MEMBER:
            raise Tampered("the first member is not the manifest")
        return json.loads(first.read().decode("utf-8"))

    def remaining_members(self) -> Iterator[_Member]:
        it = getattr(self, "_members_iter", None)
        if it is None:
            raise BackupError("read the manifest first")
        return it


# ---------------------------------------------------------------------------
# Identity files
# ---------------------------------------------------------------------------

def identity_member(rel: str) -> bool:
    """Whether `rel`, a name below `identity/`, is a file the identity
    folder holds (IDENTITY_FILES, ARCHIVE_FILES in an ARCHIVE_DIR)."""
    parts = rel.split("/")
    if len(parts) == 1:
        return rel in IDENTITY_FILES
    return (len(parts) == 3 and parts[0] == PREVIOUS_DIRNAME
            and ARCHIVE_DIR.fullmatch(parts[1]) is not None and parts[2] in ARCHIVE_FILES)


def identity_path(identity_dir: Path, rel: str) -> Path:
    """Where identity member `rel` is written: inside `identity_dir` by the
    name's rule and by where the folder resolves, or Tampered."""
    path = identity_dir / rel
    if not identity_member(rel) or not path.resolve().is_relative_to(identity_dir.resolve()):
        raise Tampered(f"identity member {rel!r} is no file of the identity folder")
    return path


def identity_files(identity_dir: Optional[Path]) -> List[Tuple[str, Path]]:
    """(member name, path) for every file the backup carries out of the
    identity dir (identity_member): the info, the certificate, the proof
    and the rotation archive; never a private key, TLS material, the account
    file or `.api_secret`, at any depth."""
    if identity_dir is None or not identity_dir.is_dir():
        return []
    out = []
    for path in sorted(identity_dir.rglob("*")):
        rel = path.relative_to(identity_dir).as_posix()
        if path.is_file() and identity_member(rel):
            out.append((IDENTITY_PREFIX + rel, path))
    return out


# ---------------------------------------------------------------------------
# PostgreSQL side
# ---------------------------------------------------------------------------

@dataclass
class PgTarget:
    """One database on one server, seen through two roles: `user` runs the
    app and owns the data; `admin` (a superuser — `postgres` on the launcher's
    cluster, the same `musicai` on Docker) creates, renames and drops
    databases from `maintenance_db`."""
    host: str
    port: int
    dbname: str
    user: str
    password: str
    admin_user: Optional[str] = None
    admin_password: Optional[str] = None
    maintenance_db: str = "postgres"
    pg_bin: Optional[Path] = None

    def connect(self, dbname: Optional[str] = None, *, admin: bool = False, **kw):
        return psycopg2.connect(
            host=self.host, port=self.port, dbname=dbname or self.dbname,
            user=(self.admin_user or self.user) if admin else self.user,
            password=(self.admin_password if self.admin_user else self.password) if admin else self.password,
            **kw)

    def reach(self, dbname: Optional[str] = None, *, admin: bool = False):
        """`connect` for a restore's first sessions, asked for while nothing is
        touched yet: a server that does not answer or refuses the password is
        said in words (Refused), the driver's own going to the log."""
        from desktop import db_init
        try:
            return self.connect(dbname, admin=admin)
        except psycopg2.OperationalError as e:
            logger.error("no session for a restore: %s", str(e).strip())
            raise Refused(PASSWORD_REFUSED if db_init.login_refused(e) else NOT_ACCEPTING) from e

    def tool(self, name: str) -> str:
        exe = name + (".exe" if sys.platform == "win32" else "")
        if self.pg_bin:
            candidate = Path(self.pg_bin) / exe
            if candidate.exists():
                return str(candidate)
        found = shutil.which(name)
        if not found:
            raise BackupError(f"{name} not found — set PG_BIN to the PostgreSQL bin directory")
        return found

    def tool_env(self, *, admin: bool = False) -> dict:
        env = os.environ.copy()
        env["PGPASSWORD"] = (self.admin_password or "") if admin and self.admin_user else self.password
        env["PGCLIENTENCODING"] = "UTF8"
        return env


NOT_ACCEPTING = "PostgreSQL does not accept connections. Nothing was changed."
PASSWORD_REFUSED = "PostgreSQL refuses the password Sautium has for it. Nothing was changed."

# What ends the making, the reading or the merging of a file with words for the
# person, never a traceback: said_failure has them
FAILURES = (BackupError, psycopg2.Error, OSError)


def said_failure(e: Exception, act: str, path: Path) -> str:
    """Why it ended, for the person. `act`: what was being done to the file
    (`written`, `read`); `path`: the file, or the folder it was to be made
    in. A refusal of the system about anything else names that."""
    if isinstance(e, psycopg2.Error):
        # the server's first line: a stopped node reads as "connection refused"
        return "database: " + (str(e).strip().splitlines() or ["unavailable"])[0]
    if isinstance(e, OSError) and not isinstance(e, ConnectionError):
        reason = e.strerror or str(e)
        at = Path(e.filename) if isinstance(e.filename, str) else path
        if at == path or path in at.parents:
            return f"The backup file could not be {act}: {reason}: {path}"
        return f"{reason}: {at}"
    return str(e)


def _end_sessions(target: PgTarget, app: str) -> None:
    """End the database sessions that call themselves `app`, whatever they
    wait for. A client killed is not enough: the server finds it gone when it
    next has something to say to it, and a session that waits for a lock has
    nothing to say until it is given, then holds it. Ended, not cancelled: a
    cancel that comes between two statements is dropped."""
    try:
        conn = target.connect()
        try:
            with conn, conn.cursor() as cur:
                cur.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE application_name = %s",
                            (app,))
        finally:
            conn.close()
    except psycopg2.Error as e:
        logger.warning("the backup's sessions are left to end by themselves: %s", str(e).strip())


def _spawn_kwargs(low_priority: bool) -> dict:
    kw: dict = {}
    if sys.platform == "win32":
        flags = subprocess.CREATE_NO_WINDOW
        if low_priority:
            flags |= subprocess.BELOW_NORMAL_PRIORITY_CLASS
        kw["creationflags"] = flags
    elif low_priority:
        kw["preexec_fn"] = lambda: os.nice(PG_PRIORITY_NICE)
    return kw


def _stderr_tail(tmp, limit: int = 2000) -> str:
    tmp.seek(0)
    data = tmp.read()
    return data[-limit:].decode("utf-8", "replace").strip()


_WORKING_SQL = "tablename LIKE ANY(%(working)s)"
_EXCLUDED_SQL = "(tablename LIKE ANY(%(likes)s) AND tablename <> ALL(%(riding)s))"


def _tables(conn, which: str) -> List[str]:
    with conn.cursor() as cur:
        cur.execute(f"""SELECT tablename FROM pg_tables
                         WHERE schemaname = 'public' AND {which}
                         ORDER BY tablename""",
                    {"likes": EXCLUDED_TABLE_LIKES, "riding": RIDING_TABLES, "working": WORKING_TABLE_LIKES})
        return [r[0] for r in cur.fetchall()]


def own_tables(conn) -> List[str]:
    """The tables whose rows a backup carries."""
    return _tables(conn, f"NOT {_EXCLUDED_SQL}")


def excluded_tables(conn) -> List[str]:
    """The tables whose schema alone a backup carries (EXCLUDED_TABLE_LIKES
    less RIDING_TABLES and WORKING_TABLE_LIKES)."""
    return _tables(conn, f"{_EXCLUDED_SQL} AND NOT {_WORKING_SQL}")


def working_tables(conn) -> List[str]:
    """The tables a backup has nothing of (WORKING_TABLE_LIKES)."""
    return _tables(conn, _WORKING_SQL)


def table_counts(conn, tables: List[str]) -> Dict[str, int]:
    counts = {}
    with conn.cursor() as cur:
        for t in tables:
            cur.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(t)))
            counts[t] = int(cur.fetchone()[0])
    return counts


def table_bytes(conn, tables: List[str]) -> int:
    """What the tables take on the disk, their indexes and long values with
    them: the room a restore of them needs (_room_to_restore)."""
    with conn.cursor() as cur:
        cur.execute("SELECT coalesce(sum(pg_total_relation_size(format('public.%%I', t)::regclass)), 0)::bigint "
                    "FROM unnest(%s) AS t", (tables,))
        return int(cur.fetchone()[0])


def _database_facts(conn, dbname: str) -> dict:
    with conn.cursor() as cur:
        cur.execute("SHOW server_version")
        server_version = cur.fetchone()[0]
        cur.execute("""SELECT datlocprovider, datcollate, datctype, datlocale,
                              pg_encoding_to_char(encoding)
                         FROM pg_database WHERE datname = %s""", (dbname,))
        prov, collate, ctype, loc, enc = cur.fetchone()
        cur.execute("SELECT extname FROM pg_extension WHERE extname <> 'plpgsql' ORDER BY 1")
        extensions = [r[0] for r in cur.fetchall()]
        excluded = excluded_tables(conn)
        held = []
        for t in excluded:
            cur.execute(sql.SQL("SELECT EXISTS (SELECT 1 FROM {})").format(sql.Identifier(t)))
            if cur.fetchone()[0]:
                held.append(t)
        cur.execute("SELECT filename FROM _schema_migrations ORDER BY id")
        migrations = [r[0] for r in cur.fetchall()]
    return {
        "server_version": server_version,
        "locale": {"provider": prov, "collate": collate, "ctype": ctype,
                   "locale": loc, "encoding": enc},
        "extensions": extensions,
        "excluded": excluded,
        # the excluded tables that held rows: what a restore names as not brought
        "excluded_held": held,
        "migrations": migrations,
    }


def code_migrations() -> List[str]:
    return sorted(p.name for p in MIGRATIONS_DIR.glob("*.sql"))


def code_identity_rule() -> Optional[int]:
    """`uuid_utils.IDENTITY_RULE` of the backend beside this package: the
    backend process has it on its path; the launcher reads the file."""
    try:
        import uuid_utils
        return int(uuid_utils.IDENTITY_RULE)
    except ImportError:
        pass
    import re
    path = Path(__file__).resolve().parent.parent / "backend" / "uuid_utils.py"
    try:
        m = re.search(r"^IDENTITY_RULE\s*=\s*(\d+)", path.read_text(encoding="utf-8"), re.M)
    except OSError:
        return None
    return int(m.group(1)) if m else None


def check_compatible(manifest: dict, *, migrations: Optional[List[str]] = None,
                     identity_rule: Optional[int] = None) -> None:
    """A dump written by newer code must not land under older code: the
    migration runner would skip files it does not know about, and the
    identity-rule pass would re-normalize a newer rule's data down to an
    older one and mark it done. Refuse with 'update first'."""
    known = set(code_migrations() if migrations is None else migrations)
    applied = list(manifest.get("migrations") or [])
    unknown = [m for m in applied if m.endswith(".sql") and m not in known]
    if unknown:
        raise Refused(f"the backup was written by a newer Sautium ({unknown[0]} is "
                      "unknown here) — update, then restore")
    rule = code_identity_rule() if identity_rule is None else identity_rule
    rules = [int(m[len("identity_rule_v"):]) for m in applied
             if m.startswith("identity_rule_v") and m[len("identity_rule_v"):].isdigit()]
    if rule is not None and rules and max(rules) > rule:
        raise Refused(f"the backup carries identity rule v{max(rules)}; this Sautium "
                      f"is at v{rule} — update, then restore")


# ---------------------------------------------------------------------------
# The machine
# ---------------------------------------------------------------------------

def machine_facts(anchor: Optional[Path]) -> Optional[dict]:
    """This machine as a backup names it and a restore compares it: the id
    kept in `<anchor>/machine.json` (made at its first need), the platform
    and the runtime. `anchor` is the node's own folder — the launcher's
    local data folder, a Docker node's /app/data — so the id outlives a
    dropped database and a recreated container, and leaves with no identity
    file and no backup. None without an anchor."""
    if anchor is None:
        return None
    path = Path(anchor) / MACHINE_FILE
    if not path.exists():
        Path(anchor).mkdir(parents=True, exist_ok=True)
        body = json.dumps({"id": os.urandom(16).hex()}).encode("utf-8")
        tmp = path.with_name(f"{MACHINE_FILE}.{os.urandom(6).hex()}.tmp")
        tmp.write_bytes(body)
        try:
            os.link(tmp, path)                   # whole, and the first maker's id stands
        except FileExistsError:
            pass
        except OSError:
            # a filesystem without hard links: made exclusively, in one write
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            except FileExistsError:
                pass
            else:
                with os.fdopen(fd, "wb") as fp:
                    fp.write(body)
        finally:
            tmp.unlink()
    try:
        machine_id = json.loads(path.read_text(encoding="utf-8"))["id"]
    except (ValueError, KeyError, TypeError) as e:
        raise BackupError(f"{path} is damaged ({e}) — remove it, and this machine is named anew")
    container = Path("/.dockerenv").exists() or Path("/run/.containerenv").exists()
    return {"id": str(machine_id), "platform": sys.platform,
            "runtime": "docker" if container else "native"}


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------

def backup_filename(pubkey: str, when: Optional[datetime] = None) -> str:
    when = when or datetime.now(timezone.utc)
    return f"sautium-backup-{pubkey[:12]}-{when.strftime('%Y-%m-%d')}{FILE_SUFFIX}"


def _unique_path(directory: Path, name: str) -> Path:
    path = directory / name
    if not path.exists():
        return path
    stem = name[:-len(FILE_SUFFIX)]
    return directory / f"{stem}-{datetime.now(timezone.utc).strftime('%H%M%S')}{FILE_SUFFIX}"


def create_backup(out_dir: Path, *, target: PgTarget, seed: bytes, username: str,
                  identity_dir: Optional[Path] = None,
                  app_commit: Optional[str] = None, app_build: Optional[str] = None,
                  machine: Optional[dict] = None,
                  progress: Optional[ProgressFn] = None,
                  cancel: Optional[CancelToken] = None,
                  wait_ok: Optional[Callable[[], None]] = None,
                  chunk_size: int = CHUNK_SIZE) -> dict:
    """Write `<out_dir>/sautium-backup-<node>-<date>.sbk`, keyed on the
    identity seed `seed` (the node's own: the header names its public key
    and `username`). The row counts in
    the manifest and the dump come from ONE snapshot (`pg_export_snapshot` →
    `pg_dump --snapshot`), so a restore can be checked against them exactly
    even while the node keeps writing. `wait_ok()` is called before anything
    is held here and before every read, and blocks while the caller wants the
    job paused (the load meter's playback hold); `cancel` ends the job, its
    pg_dump and its sessions whatever they wait for, and removes the partial
    file.
    `machine` is the machine it is made on (machine_facts), which a restore
    compares with its own.

    Returns {"path", "size", "sha256", "manifest"}."""
    progress = progress or (lambda *_a, **_k: None)
    cancel = cancel or CancelToken()
    wait_ok = wait_ok or (lambda: None)
    pubkey = seed_pubkey(seed)
    wait_ok()
    out_dir.mkdir(parents=True, exist_ok=True)
    final_path = _unique_path(out_dir, backup_filename(pubkey))
    part_path = final_path.with_name(final_path.name[:-len(FILE_SUFFIX)] + PART_SUFFIX)

    def check_cancel() -> None:
        if cancel.event.is_set():
            raise Cancelled("backup cancelled")

    def end() -> None:
        if proc is not None:
            proc.kill()
        _end_sessions(target, app)

    progress("counting")
    app = f"sautium-backup-{os.urandom(8).hex()}"
    conn = proc = None
    stderr = tempfile.TemporaryFile()
    cancel.add(end)
    try:
        check_cancel()
        conn = target.connect(application_name=app)
        # Again: a Cancel that came as it connected found no session to end
        check_cancel()
        # The session's, and before the snapshot: a table whose place changed
        # after it would be read as empty, or not be there for pg_dump
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock_shared(%s)", (TABLES_LOCK_KEY,))
        conn.set_session(isolation_level=psycopg2.extensions.ISOLATION_LEVEL_REPEATABLE_READ,
                         readonly=True, autocommit=False)
        with conn.cursor() as cur:
            cur.execute("SELECT pg_export_snapshot()")
            snapshot = cur.fetchone()[0]
            cur.execute("SAVEPOINT counting")
        facts = _database_facts(conn, target.dbname)
        migrations = facts.pop("migrations")
        tables = own_tables(conn)
        counts = table_counts(conn, tables)
        size = table_bytes(conn, tables)
        working = working_tables(conn)
        # The count's read locks go, the snapshot stays: this session waits
        # for pg_dump from here on, which no lock graph shows, so a table it
        # held would close a ring PostgreSQL sees no deadlock in — it for
        # pg_dump, pg_dump for who asked for the table, that one for it
        with conn.cursor() as cur:
            cur.execute("ROLLBACK TO SAVEPOINT counting")
        check_cancel()
        manifest = {
            "format_version": FORMAT_VERSION,
            "created_at": _now_iso(),
            "app": {"commit": app_commit, "build": app_build},
            "node": {"pubkey": pubkey, "username": username},
            "database": {"name": target.dbname, "snapshot": snapshot, "tables": counts,
                         "bytes": size, **facts},
            "migrations": migrations,
            "identity_files": [name[len(IDENTITY_PREFIX):] for name, _ in identity_files(identity_dir)],
            "machine": machine,
        }

        with open(part_path, "wb") as fp:
            writer = BackupWriter(fp, seed=seed, username=username, chunk_size=chunk_size,
                                  created_at=manifest["created_at"])
            writer.add_member(MANIFEST_MEMBER, _canonical(manifest))

            progress("dumping", bytes=0)
            cmd = [target.tool("pg_dump"), "-h", target.host, "-p", str(target.port),
                   "-U", target.user, "-d", target.dbname, "-Fc",
                   *[f"--exclude-table-data=public.{t}" for t in facts["excluded"]],
                   *[f"--exclude-table=public.{t}" for t in working],
                   f"--snapshot={snapshot}"]
            wait_ok()
            check_cancel()
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=stderr,
                                    env={**target.tool_env(), "PGAPPNAME": app}, **_spawn_kwargs(True))
            writer.start_member(DB_MEMBER)
            last_report = time.monotonic()
            while True:
                wait_ok()
                check_cancel()
                block = proc.stdout.read(READ_BLOCK)
                if not block:
                    break
                writer.write(block)
                now = time.monotonic()
                if now - last_report >= 0.5:
                    last_report = now
                    progress("dumping", bytes=writer.plaintext_bytes)
            check_cancel()
            rc = proc.wait()
            if rc != 0:
                raise BackupError(f"pg_dump failed (exit {rc}): {_stderr_tail(stderr)}")
            dump = writer.end_member()
            progress("dumping", bytes=writer.plaintext_bytes)

            progress("identity")
            for name, path in identity_files(identity_dir):
                check_cancel()
                writer.add_member(name, path.read_bytes())
            summary = writer.finish()
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(part_path, final_path)
    except BaseException as e:
        if proc is not None and proc.poll() is None:
            end()
            proc.wait()
        part_path.unlink(missing_ok=True)
        if cancel.event.is_set() and isinstance(e, psycopg2.Error):
            raise Cancelled("backup cancelled") from e
        raise
    finally:
        cancel.remove(end)
        stderr.close()
        if conn is not None:
            conn.close()
    logger.info("backup written: %s (%d bytes, dump %d bytes)", final_path,
                summary["size"], dump["size"])
    return {"path": final_path, "size": summary["size"], "sha256": summary["sha256"],
            "dump_size": dump["size"], "manifest": manifest}


# ---------------------------------------------------------------------------
# Restore
# ---------------------------------------------------------------------------

# What the owner made, chose or was given, and could not have again from a
# scan, a release or the network: a row of any of these is his data. Which
# rows, where the node writes some of a table's itself. Every table of the
# schema is on this side or named on the other in tests/test_own_data_db.py.
OWN_DATA_TABLES = {
    "media_files": "TRUE", "hqp_library_files": "TRUE",
    "listening_history": "TRUE", "listening_sessions": "TRUE", "demo_plays": "TRUE",
    "friends": "TRUE", "friend_requests": "TRUE", "p2p_messages": "TRUE",
    "invite_tokens": "TRUE", "sent_invites": "TRUE", "p2p_node_bans": "TRUE",
    "chat_sessions": "TRUE", "user_gear": "TRUE",
    "hqp_ab_sittings": "TRUE", "hqp_benchmark_runs": "TRUE",
    "artist_photos": "source = 'owner'", "artist_photo_refusals": "TRUE",
    "ai_album_refusals": "TRUE", "ai_artist_refusals": "TRUE",
    "lastfm_import": "TRUE", "listenbrainz_import": "TRUE", "pending_scrobbles": "TRUE",
    "lastfm_outbox": "TRUE", "listenbrainz_outbox": "TRUE",
    "withheld_records": "TRUE", "p2p_witness": "TRUE",
    "support_reports": "TRUE", "support_warrants": "TRUE",
}


def _db_exists(admin_conn, dbname: str) -> bool:
    with admin_conn.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (dbname,))
        return cur.fetchone() is not None


def has_own_data(conn) -> bool:
    """Whether a database holds anything a restore would destroy
    (OWN_DATA_TABLES). A fresh node (schema, seed, settings) has none of it
    and may be replaced without asking twice."""
    with conn.cursor() as cur:
        cur.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        present = {r[0] for r in cur.fetchall()}
        for t, rows in OWN_DATA_TABLES.items():
            if t not in present:
                continue
            cur.execute(sql.SQL("SELECT EXISTS (SELECT 1 FROM {} WHERE {})").format(sql.Identifier(t), sql.SQL(rows)))
            if cur.fetchone()[0]:
                return True
    return False


# host_requests' columns of the deltas after it was made, which a replaced
# database may lack: the agent's checkout (B-303), and what the last update
# measured on this machine (UPDATE-STAGES-1, B-412) — the machine's, so they
# follow it as its answers do
_HOST_REQUESTS_LATER = ("root", "copied_bytes", "copy_seconds", "restart_seconds")


def machine_state(conn) -> dict:
    """What a database holds of the machine it runs on: its MACHINE_SETTINGS
    rows (key, value as JSON text, updated_at), whether the birth preset
    step ran on it, the host agent's answers (`host_requests`, as text), and
    the HQPlayers it met at a name every machine gives itself (host, port
    and _HQP_SAME). Read from the database a restore replaces."""
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.user_settings') IS NOT NULL, "
                    "to_regclass('public._schema_migrations') IS NOT NULL")
        has_settings, has_ledger = cur.fetchone()
        rows: list = []
        if has_settings:
            cur.execute("SELECT key, value::text, updated_at FROM user_settings WHERE key = ANY(%s) "
                        "ORDER BY key", (sorted(MACHINE_SETTINGS),))
            rows = cur.fetchall()
        marked = False
        if has_ledger:
            cur.execute("SELECT EXISTS (SELECT 1 FROM _schema_migrations WHERE filename = %s)",
                        (BIRTH_PRESET_STEP,))
            marked = cur.fetchone()[0]
        cur.execute("SELECT to_regclass('public.host_requests') IS NOT NULL, "
                    "to_regclass('public.hqp_endpoints') IS NOT NULL")
        has_requests, has_endpoints = cur.fetchone()
        requests: list = []
        if has_requests:
            # The replaced database may predate a delta this code knows (the
            # code updated, the node not started since): a column it lacks
            # reads as NULL, as a table it lacks reads as no rows.
            cur.execute("SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' "
                        "AND table_name = 'host_requests'")
            has = {r[0] for r in cur.fetchall()}
            later = ", ".join(c if c in has else "NULL" for c in _HOST_REQUESTS_LATER)
            cur.execute(f"SELECT verb::text, asked_at, outcome::text, detail, release, report, answered_at, {later} "
                        "FROM host_requests")
            requests = cur.fetchall()
        hqp: list = []
        if has_endpoints:
            cur.execute(f"SELECT host, port, {', '.join(_HQP_SAME)} FROM hqp_endpoints "
                        f"WHERE host IS NOT NULL AND host_cpu IS NOT NULL AND {_HERE_HOSTS_SQL}")
            hqp = cur.fetchall()
    return {"settings": rows, "birth_marked": marked, "host_requests": requests, "hqp_here": hqp}


def fit_to_machine(conn, manifest: dict, here: Optional[dict], held: Optional[dict]) -> dict:
    """Make a restored database read as the machine it lands on, in the
    caller's transaction (RESTORE-FIT-1):

      * each dump's completion marker goes — the dump's tables never ride —
        and is said; the slice ledgers that held rows are said; what is told
        of an earlier restore's cut goes too;
      * onto ANOTHER machine — or one the backup does not name (`unknown`:
        made before machines were named) — every MACHINE_SETTINGS key is the
        replaced database's own row (`held`, machine_state), or none, so
        this machine's defaults and profile answer; the birth preset step
        follows the replaced database (unmarked where it never ran, so this
        machine's preset applies at the next start), and so do the host
        agent's answers (`host_requests`); and the HQPlayer rows at a name
        every machine gives itself (loopback, the Docker host: on this
        machine they would name its own HQPlayer) lose their address — kept
        with their library, measurements and comparisons, offered by no
        picker and dialled by nothing — but for one the replaced database
        met there under the same name, product and hardware: this
        machine's own HQPlayer, which stays as it is;
      * a backup of a database that read no letter outside ASCII (a
        launcher's of before 0.3.19), in one that does, is marked for the
        backend to decide again what was decided so (db_init.LETTERS_GIVEN).

    `here` is machine_facts of this machine. Returns what was done, its
    `notes` the person's lines."""
    backed = manifest.get("machine") or {}
    if here is None or not backed.get("id"):
        kind = "unknown"
    else:
        kind = "same" if backed["id"] == here["id"] else "another"
    notes: List[str] = []
    kept: List[str] = []
    reset: List[str] = []
    unaddressed: List[dict] = []
    from desktop import db_init
    database = manifest.get("database") or {}
    with conn.cursor() as cur:
        if (database.get("locale") or {}).get("ctype") in db_init.C_LETTERS:
            cur.execute("""INSERT INTO _schema_migrations (filename)
                           SELECT %s FROM pg_database WHERE datname = current_database() AND datctype <> ALL(%s)
                           ON CONFLICT (filename) DO NOTHING""",
                        (db_init.LETTERS_GIVEN, list(db_init.C_LETTERS)))
        cur.execute("SELECT count(*) FROM user_settings")
        before = cur.fetchone()[0]
        cur.execute("DELETE FROM user_settings WHERE key = ANY(%s) RETURNING key",
                    ([*DUMP_MARKERS, *DUMP_LOADING, *DUMP_REFUSED, *DUMP_WISHED, *DUMP_STOPPED, SETTLED_REPORT],))
        markers = sorted({r[0] for r in cur.fetchall()} & set(DUMP_MARKERS))
        for key in markers:
            notes.append(f"The {DUMP_MARKERS[key]} dump was not in the backup; load it again here.")
        held_tables = set(database.get("excluded_held") or [])
        slices = sorted(t for t, marker in SLICE_LEDGERS.items()
                        if t in held_tables and marker not in markers)
        if slices:
            families = " and ".join(DUMP_MARKERS[SLICE_LEDGERS[t]] for t in slices)
            notes.append(f"The {families} slices this node had taken were not in the backup; "
                         "it asks the network for them again.")
        if kind != "same":
            cur.execute("DELETE FROM user_settings WHERE key = ANY(%s) RETURNING key",
                        (sorted(MACHINE_SETTINGS),))
            dropped = {r[0] for r in cur.fetchall()}
            rows = (held or {}).get("settings") or []
            for key, value, updated_at in rows:
                cur.execute("INSERT INTO user_settings (key, value, updated_at) VALUES (%s, %s::jsonb, %s)",
                            (key, value, updated_at))
            kept = sorted(r[0] for r in rows)
            reset = sorted(dropped - set(kept))
            if held and held["birth_marked"]:
                cur.execute("INSERT INTO _schema_migrations (filename) VALUES (%s) "
                            "ON CONFLICT (filename) DO NOTHING", (BIRTH_PRESET_STEP,))
            else:
                cur.execute("DELETE FROM _schema_migrations WHERE filename = %s", (BIRTH_PRESET_STEP,))
            cur.execute("DELETE FROM host_requests")
            for row in (held or {}).get("host_requests") or []:
                cur.execute("INSERT INTO host_requests (verb, asked_at, outcome, detail, release, report, "
                            f"answered_at, {', '.join(_HOST_REQUESTS_LATER)}) VALUES (%s::host_verb, %s, "
                            f"%s::host_outcome, %s, %s, %s, %s{', %s' * len(_HOST_REQUESTS_LATER)})", row)
            mine = [list(r) for r in (held or {}).get("hqp_here") or []]
            same = " AND ".join(f"e.{c} IS NOT DISTINCT FROM m.{c}" for c in _HQP_SAME)
            cur.execute(f"""UPDATE hqp_endpoints SET host = NULL, port = NULL
                             WHERE host IS NOT NULL AND {_HERE_HOSTS_SQL}
                               AND id NOT IN (
                                   SELECT e.id FROM hqp_endpoints e
                                     JOIN jsonb_to_recordset(%s::jsonb) AS m(host text, port int,
                                          hqp_name text, product text, host_cpu text,
                                          host_cores smallint, host_gpu text)
                                       ON e.host = m.host AND e.port = m.port AND {same})
                         RETURNING id, name""",
                        (json.dumps([dict(zip(("host", "port", *_HQP_SAME), r)) for r in mine]),))
            unaddressed = [{"id": r[0], "name": r[1]} for r in sorted(cur.fetchall())]
            notes.append(("This backup was made on another machine" if kind == "another" else
                          "This backup does not say which machine made it")
                         + ", so this machine keeps its own settings for AI models, analysis, the "
                           "audio output, the HQPlayer and the dumps.")
            if unaddressed and "hqplayer.host" not in kept:
                many = len(unaddressed) > 1
                notes.append(f"The HQPlayer{'s' if many else ''} on the machine the backup was made on "
                             f"({', '.join(u['name'] for u in unaddressed)}) {'are' if many else 'is'} "
                             "not dialled here; pick an HQPlayer again in Audio output.")
        cur.execute("SELECT count(*) FROM user_settings")
        after = cur.fetchone()[0]
    return {"machine": kind, "markers": markers, "slices": slices, "settings_kept": kept,
            "settings_reset": reset, "hqp_unaddressed": unaddressed,
            "settings_delta": after - before, "notes": notes}


def _terminate_sessions(admin_conn, dbname: str) -> None:
    with admin_conn.cursor() as cur:
        cur.execute("""SELECT pg_terminate_backend(pid) FROM pg_stat_activity
                        WHERE datname = %s AND pid <> pg_backend_pid()""", (dbname,))


def _drop_database(admin_conn, dbname: str) -> None:
    _terminate_sessions(admin_conn, dbname)
    with admin_conn.cursor() as cur:
        cur.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(dbname)))


def _rename_database(admin_conn, old: str, new: str) -> None:
    """Sessions are terminated first; a client that reconnected in between
    (the backend is stopped by contract, but a psql or an MCP server may
    not be) gets one more termination before the error stands."""
    stmt = sql.SQL("ALTER DATABASE {} RENAME TO {}").format(sql.Identifier(old), sql.Identifier(new))
    for attempt in (1, 2):
        _terminate_sessions(admin_conn, old)
        try:
            with admin_conn.cursor() as cur:
                cur.execute(stmt)
            return
        except psycopg2.errors.ObjectInUse:
            if attempt == 2:
                raise


def _create_database(admin_conn, dbname: str, owner: str) -> None:
    """The dump carries no CREATE DATABASE (it is restored under whatever
    name the caller picked). The locale is this node's (db_init.node_locale),
    never the one the manifest names: the rows hold nothing of it, and the
    restore builds every index anew."""
    from desktop import db_init
    with admin_conn.cursor() as cur:
        cur.execute(sql.SQL("CREATE DATABASE {} OWNER {} TEMPLATE template0 ENCODING 'UTF8' {}").format(
            sql.Identifier(dbname), sql.Identifier(owner), db_init.node_locale(cur)))


# The swap — the live database renamed away, the restored one into its place —
# is the one part of a restore a cut can catch between two whole databases,
# so what a later start needs is written in the server itself: the restored
# database carries _WHOLE from the moment nothing of it is left to do, and the
# session that swaps holds SWAP_LOCK_KEY on the maintenance database, so a
# start that finds the name free tells a swap at work from one that was cut.
SWAP_LOCK_KEY = 0x53425357            # "SBSW"
_WHOLE = "Sautium: restored whole, ready to take the node's database's place"
_WHOLE_ONE_KEPT = _WHOLE + "; the one of before is kept"
# What a cut anywhere before that leaves goes at the next start: the copy being
# made says so from its first moment, and the restore making it holds
# RESTORE_LOCK_KEY, shared, for as long as it runs.
RESTORE_LOCK_KEY = 0x53425253         # "SBRS"
_FILLING = "Sautium: a restore is filling this database"
# One restore of a database at a time, whoever began it: they fill one copy, and
# a second's first act is to drop it, however long the first one worked on it.
# Held alone, beside the database's name, by the session a restore does its
# maintenance in (hold_restore), so one that dies leaves none. A key of its own:
# RESTORE_LOCK_KEY is any restore's on the server, and a node's start takes it
# to remove what a cut one left, which is no reason to refuse.
RESTORING_LOCK_KEY = 0x5342524E       # "SBRN"
RESTORE_AT_WORK = ("Another restore of this database is under way. Wait until it has finished. "
                   "This one did not start, and nothing was changed.")
# A cut restore's end, told on the page (backend/entrypoint.py writes it)
SETTLED_REPORT = "restore.settled"


def _staging(dbname: str) -> str:
    return f"{dbname}__restore"


def _previous(dbname: str) -> str:
    return f"{dbname}__previous"


def _say_of(admin_conn, dbname: str, words: str) -> None:
    with admin_conn.cursor() as cur:
        cur.execute(sql.SQL("COMMENT ON DATABASE {} IS {}").format(sql.Identifier(dbname), sql.Literal(words)))


def _say_whole(admin_conn, dbname: str, kept: bool) -> None:
    _say_of(admin_conn, dbname, _WHOLE_ONE_KEPT if kept else _WHOLE)


def _drop_left(admin_conn, staging: str, says: Optional[str]) -> None:
    """The copy a restore that was cut left beside the node's database, which
    stands: a whole database's bytes until the next restore. Only one that
    `says` it is a restore's, while none is at work, and with nobody
    connected to it — no session is ended here."""
    if says not in (_FILLING, _WHOLE, _WHOLE_ONE_KEPT):
        return
    with admin_conn.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(%s)", (RESTORE_LOCK_KEY,))
        if not cur.fetchone()[0]:
            return
        try:
            cur.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(staging)))
        except psycopg2.Error as e:
            logger.warning("%s, left by a restore that was cut, stays: %s", staging, e)
        else:
            logger.info("%s, left by a restore that was cut, is removed", staging)


class Settled(NamedTuple):
    """What became of a restore's swap that was cut."""
    finished: bool      # the backup is in place; else undone, and still to be restored
    words: str          # what was done, for the person


def settle_swap(target: PgTarget, *, again: bool = False) -> Optional[Settled]:
    """What a restore that was cut left, at a node's start. No database under
    the node's name: the restore's swap was cut, and is finished where the
    restored database is whole, else undone — the database it had renamed away
    goes back. Which of the two it was; None where there is nothing to settle:
    the name is held — by a swap that was at work a moment ago, whose end is
    waited for — or no restore left anything here. The copy a restore left
    beside a database that stands goes (_drop_left). An update's way back that
    was cut (scripts/host_agent.py `_restore`) leaves the name free too: both
    its databases say so, and that one is the host agent's to finish. `again`:
    the restore is run anew, so the one kept goes back first, to be kept by
    this one."""
    name, staging, previous = target.dbname, _staging(target.dbname), _previous(target.dbname)
    admin = target.connect(target.maintenance_db, admin=True, connect_timeout=5)
    admin.autocommit = True
    try:
        with admin.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock(%s)", (SWAP_LOCK_KEY,))
            cur.execute("SELECT datname, shobj_description(oid, 'pg_database') FROM pg_database")
            held = dict(cur.fetchall())
        if name in held:
            _drop_left(admin, staging, held.get(staging))
            return None
        if {f"{name}_pre_update", f"{name}_failed_update"} <= held.keys():
            return None
        kept = held.get(staging) == _WHOLE_ONE_KEPT and previous in held
        if held.get(staging) in (_WHOLE, _WHOLE_ONE_KEPT) and not (again and kept):
            _rename_database(admin, staging, name)
            return Settled(True, "The last restore was cut off. It was finished: the backup is in place"
                           + (f", and the database of before it is kept as {previous}." if kept else "."))
        if previous in held:
            _rename_database(admin, previous, name)
            _drop_left(admin, staging, held.get(staging))
            return Settled(False, "The last restore was cut off and was undone: this node's database is as it "
                           "was before it.")
        return None
    finally:
        admin.close()


# What a restore needs beside the live database: the restored one, a fifth
# more for its index builds and the journal (as an update's copy asks, the
# host agent's _room_for_copy). A backup that names no size (made before
# 2026-12-23) is refused only where its own bytes would not fit; what it is
# likely to take is the master's ratio, 11 GB out of a 3.3 GB file, and is a
# warning in the log.
_ROOM_SPARE = 1 << 30
_BYTES_PER_FILE_BYTE = 3.4


def free_where_kept(admin_conn) -> Optional[int]:
    """The bytes free on the volume of the server's data folder: read here
    where the server is this machine's (the launcher's), else asked of the
    server's own machine, which stands in that folder (Docker's container).
    None: it did not say. A restore asks it here, a dump's load in
    dump_common.free_in_database."""
    with admin_conn.cursor() as cur:
        try:
            cur.execute("SHOW data_directory")
            folder = Path(cur.fetchone()[0])
            if folder.is_dir():
                return shutil.disk_usage(folder).free
            cur.execute("CREATE TEMP TABLE said_free (line text)")
            cur.execute("COPY said_free FROM PROGRAM 'df -B1 --output=avail .'")
            cur.execute("SELECT line FROM said_free")
            return int(cur.fetchall()[-1][0])
        except (OSError, ValueError, psycopg2.Error) as e:
            logger.warning("the free space where the database is kept is not known: %s", e)
            return None


def hold_restore(target: PgTarget):
    """The place of the one restore of `target.dbname`: the session it does its
    maintenance in, held until that closes. RestoreAtWork, at once, beside
    another. Asked for by a caller with something to stop first (the launcher's
    services), who hands it to restore_database; else by that itself."""
    admin = target.reach(target.maintenance_db, admin=True)
    try:
        admin.autocommit = True
        with admin.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s, hashtext(%s))", (RESTORING_LOCK_KEY, target.dbname))
            if not cur.fetchone()[0]:
                raise RestoreAtWork(RESTORE_AT_WORK)
            cur.execute("SELECT pg_advisory_lock_shared(%s)", (RESTORE_LOCK_KEY,))
    except BaseException:
        admin.close()
        raise
    return admin


def _room_to_restore(admin_conn, manifest: dict, file_size: Optional[int], leftover: str) -> None:
    """Refused where the restored database would not fit beside the live one:
    a full disk stops the server itself, the node's with it. `leftover`: an
    earlier restore's copy, dropped once there is room, so its bytes count
    as free."""
    named = (manifest.get("database") or {}).get("bytes")
    size = named or file_size
    free = free_where_kept(admin_conn) if size else None
    if free is None:
        return
    if _db_exists(admin_conn, leftover):
        with admin_conn.cursor() as cur:
            cur.execute("SELECT pg_database_size(%s)", (leftover,))
            free += int(cur.fetchone()[0])

    def need(size: float) -> int:
        return int(size * 1.2) + _ROOM_SPARE
    if free < need(size):
        raise Refused(f"Not enough free space to restore: the backup needs about {need(size) / 1024 ** 3:.1f} GB, "
                      f"and {free / 1024 ** 3:.1f} GB is free where the database is kept. Nothing was changed.")
    if named is None and free < need(size * _BYTES_PER_FILE_BYTE):
        logger.warning("The backup does not say what its database takes. It may be about %.1f GB, and %.1f GB "
                       "is free where the database is kept", need(size * _BYTES_PER_FILE_BYTE) / 1024 ** 3,
                       free / 1024 ** 3)


_BUILD_PROBE = "sautium_restore_build_probe"
_BUILD_SETTINGS = ("maintenance_work_mem", "max_parallel_maintenance_workers")


def _server_takes(target: PgTarget, dbname: str, memory: str, workers: int) -> Optional[Dict[str, str]]:
    """The index builds' settings as this server takes them for one session:
    `memory` and `workers` where they are MORE than the server's own (cut to
    the most it allows; never a session below what the server gives every
    session), and only where a parallel build under them starts. pgvector
    keeps an HNSW build's graph in dynamic shared memory, takes
    maintenance_work_mem of it whole at the build's start, and the server
    refuses the build where that does not fit — in a container, /dev/shm,
    whose size is the compose file's (PG_SHM_SIZE). pg_restore reads the dump
    once and stops at the first error, so the server is asked before it: in
    a transaction that is rolled back — nothing of the question outlives it,
    a server that dies of it included — the settings set, and an index built
    under them on an empty table: the server's own answer, whatever it keeps
    shared memory in. Whatever the server refuses of it means its own
    settings, said once: None ({}: the server gives as much already)."""
    conn = target.connect(dbname)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT name, setting::bigint, max_val::bigint FROM pg_settings WHERE name = ANY(%s)",
                        (list(_BUILD_SETTINGS),))
            held = {name: (setting, most) for name, setting, most in cur.fetchall()}
            session: Dict[str, str] = {}
            try:
                cur.execute("SELECT pg_size_bytes(%s) / 1024", (memory,))
                kb = min(cur.fetchone()[0], held["maintenance_work_mem"][1])
                if kb > held["maintenance_work_mem"][0]:
                    session["maintenance_work_mem"] = f"{kb}kB"
                workers = min(workers, held["max_parallel_maintenance_workers"][1])
                if workers > held["max_parallel_maintenance_workers"][0]:
                    session["max_parallel_maintenance_workers"] = str(workers)
                if not session:
                    return {}
                for name, value in session.items():
                    cur.execute(sql.SQL("SET LOCAL {} = %s").format(sql.Identifier(name)), (value,))
                cur.execute("SELECT current_setting('max_parallel_maintenance_workers')::int, "
                            "EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector')")
                parallel, graphs = cur.fetchone()
                if parallel > 0 and graphs:
                    cur.execute(sql.SQL("CREATE UNLOGGED TABLE {} (v vector(3)) WITH (parallel_workers = {})").format(
                        sql.Identifier(_BUILD_PROBE), sql.Literal(parallel)))
                    cur.execute(sql.SQL("CREATE INDEX ON {} USING hnsw (v vector_cosine_ops)").format(
                        sql.Identifier(_BUILD_PROBE)))
            except psycopg2.Error as e:
                # Class 53, insufficient resources — the shared memory, or memory itself — is an OperationalError
                room = ("; a Docker node's database has the room such a build needs from PG_SHM_SIZE in .env"
                        if isinstance(e, psycopg2.OperationalError) else "")
                logger.warning("the database server takes no index build at %s (%s) — the restore builds its "
                               "indexes at the server's own settings%s",
                               ", ".join(f"{name} {value}" for name, value in session.items())
                               or f"maintenance_work_mem {memory}", str(e).strip().splitlines()[0], room)
                return None
            return session
    finally:
        conn.close()            # the open transaction goes with it: rolled back


def _build_session(target: PgTarget, dbname: str) -> Optional[Dict[str, str]]:
    """The settings pg_restore's own session builds the dump's indexes
    under — more memory and more parallel workers than the server gives
    every session, by the machine's memory (machine_tier.restore_build) and
    as far as the server takes them (_server_takes); {} keeps the server's
    own, None where the server refused the machine's (and so keeps its
    own). The index builds are the restore's longest step."""
    from desktop import machine_tier
    kib = machine_tier.machine_memory_kib()
    build = machine_tier.restore_build(kib / 1024 ** 2) if kib else None
    if build is None:
        return {}
    memory, workers = build
    session = _server_takes(target, dbname, memory, min(workers, machine_tier.machine_cores() - 1))
    if session:
        logger.info("the restore's index builds run at %s (this session's own; the server keeps its settings)",
                    ", ".join(f"{name} {value}" for name, value in session.items()))
    return session


def said_duration(seconds: float) -> str:
    """A span as a person reads it: `38 s`, `4 min 51 s`, `1 h 02 min`."""
    s = int(seconds)
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} min {s % 60:02d} s"
    return f"{s // 3600} h {s % 3600 // 60:02d} min"


# What each kind of pg_restore's items after the data is to a person — the
# terminal's and the launcher's words, one source. pg_dump orders them so:
# primary and unique keys, indexes, triggers, then the references checked.
RESTORE_STEPS = {"CONSTRAINT": "building keys", "INDEX": "building indexes",
                 "TRIGGER": "adding triggers", "FK CONSTRAINT": "checking references"}


def restore_step(kind: str) -> str:
    return RESTORE_STEPS.get(kind) or f"restoring {kind.lower()} items"


def restore_up_to(file_size: int, refused: bool = False) -> Optional[int]:
    """Up to how many minutes a restore of a file of `file_size` bytes may
    take on this machine (`refused`: machine_tier.restore_minutes); None
    where its memory cannot be read."""
    from desktop import machine_tier
    kib = machine_tier.machine_memory_kib()
    return machine_tier.restore_minutes(kib / 1024 ** 2, file_size, refused) if kib else None


def _untranslated(env: dict) -> dict:
    """pg_restore's own words, as the restore reads them: a build with its
    translations (the launcher's Windows binaries) speaks the person's
    language, and its lines would match nothing."""
    env.pop("LC_ALL", None)
    env["LC_MESSAGES"], env["LANGUAGE"] = "C", ""
    return env


# How often the bytes handed to pg_restore are said, in seconds
SAY_BYTES_EVERY = 0.5

# pg_restore --verbose names every item as it starts it, on stderr
_RESTORE_ITEM = re.compile(r'^pg_restore: creating (?P<kind>[A-Z][A-Z ]*?) "(?P<tag>.*)"$')
# The kinds of item pg_dump puts after the data (its post-data section)
_AFTER_DATA = frozenset({"CONSTRAINT", "FK CONSTRAINT", "INDEX", "INDEX ATTACH", "TRIGGER", "EVENT TRIGGER",
                         "RULE", "POLICY", "STATISTICS", "MATERIALIZED VIEW DATA", "PUBLICATION",
                         "PUBLICATION TABLE"})
# A kind in a `pg_restore -l` line is followed by its schema — or by the rest
# of a longer kind's name (INDEX ATTACH, TABLE DATA, SEQUENCE SET …)
_LONGER_KIND = r"(?!(?:ATTACH|DATA|SET|OWNED) )"
_RESTORE_DATA = re.compile(r"^pg_restore: (processing data for table|executing SEQUENCE SET) ")
_RESTORE_NOISE = re.compile(r"^pg_restore: (creating|processing data|executing|connecting|implied data-only) ")


class _RestoreReport:
    """The restore's phases as they happen, from two threads in one order:
    the bytes handed to pg_restore (the restore's own thread) and pg_restore's
    verbose lines (a reader's). The data's end is said once — by the first
    item after the data, which pg_restore starts only once it has read every
    byte, or by the restore when there is none — and no count of bytes is
    said after it. Each item after the data is said as pg_restore starts it:
    its kind, its place among the items of that kind in the dump's own table
    of contents (`pg_restore -l`), its name, the time since the restore began
    — an event a line, never a timer."""

    def __init__(self, progress: ProgressFn, reader: "BackupReader", total: Optional[int],
                 started: float):
        self._progress, self._reader, self._total, self._started = progress, reader, total, started
        self._lock = threading.Lock()
        self._data_done = False
        self._past_data = False
        self._listing: Optional[List[str]] = None
        self._of: Dict[str, Optional[int]] = {}
        self._n: Dict[str, int] = {}
        self.tail: List[str] = []
        self.error: Optional[str] = None
        self.failure: Optional[BaseException] = None

    def read(self, proc: subprocess.Popen) -> None:
        """pg_restore's stderr to its end, whatever saying a line does: a
        pipe nobody drains stops pg_restore mid-write, and the restore with
        it. What saying raised ends pg_restore and is the restore's error."""
        for raw in iter(proc.stderr.readline, b""):
            if self.failure is not None:
                continue
            try:
                self.line(raw.decode("utf-8", "replace").rstrip("\r\n"))
            except BaseException as e:      # raised again on the restore's thread
                self.failure = e
                proc.kill()

    def _elapsed(self) -> float:
        return time.monotonic() - self._started

    def said_error(self) -> str:
        """pg_restore's last words, its error line first: the statement it
        quotes after it (`Command was: …`, a whole function's body) can be
        longer than the tail."""
        tail = "\n".join(self.tail).strip()
        if self.error is None or self.error in self.tail:
            return tail[-2000:]
        return f"{self.error}\n…\n{tail[-1500:]}"

    def data(self) -> None:
        with self._lock:
            if not self._data_done:
                self._progress("restoring", bytes=self._reader.bytes_read, total=self._total,
                               elapsed=self._elapsed())

    def data_end(self) -> None:
        with self._lock:
            self._end_data()

    def _end_data(self) -> None:
        if not self._data_done:
            self._data_done = True
            self._progress("restoring", bytes=self._reader.bytes_read, total=self._total,
                           elapsed=self._elapsed(), done=True)

    def listed(self, listing: Optional[List[str]]) -> None:
        with self._lock:
            self._listing = listing

    def _count(self, kind: str) -> Optional[int]:
        if self._listing is None:
            return None
        if kind not in self._of:
            entry = re.compile(r"^\d+; \d+ \d+ " + re.escape(kind) + " " + _LONGER_KIND)
            self._of[kind] = sum(1 for line in self._listing if entry.match(line)) or None
        return self._of[kind]

    def line(self, text: str) -> None:
        with self._lock:
            if _RESTORE_DATA.match(text):
                self._past_data = True
                return
            item = _RESTORE_ITEM.match(text)
            if item is None:
                if not _RESTORE_NOISE.match(text):
                    self.tail = (self.tail + [text])[-20:]
                    if text.startswith("pg_restore: error:"):
                        self.error = text
                return
            kind, tag = item["kind"], item["tag"]
            if not self._past_data or kind not in _AFTER_DATA:
                return
            self._end_data()
            self._n[kind] = self._n.get(kind, 0) + 1
            # the tag of a key, a reference or a trigger is "<table> <name>"
            name = tag.split(".", 1)[-1].rsplit(" ", 1)[-1]
            self._progress("building", kind=kind, name=name, n=self._n[kind], of=self._count(kind),
                           elapsed=self._elapsed())


def _list_contents(cmd: List[str], env: dict, report: _RestoreReport) -> subprocess.Popen:
    """`pg_restore -l` of the dump as it streams by: it reads the dump's
    table of contents, at its start, and exits — `report` then knows how
    many items of each kind follow the data. Fed the restore's own blocks
    until it goes; a listing that fails costs the counts alone."""
    lister = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, env=env, **_spawn_kwargs(False))

    def collect() -> None:
        out = lister.stdout.read()
        report.listed(out.decode("utf-8", "replace").splitlines() if lister.wait() == 0 else None)

    threading.Thread(target=collect, daemon=True, name="restore-list").start()
    return lister


def _pipe_left(e: OSError) -> bool:
    """A write into a pipe whose reader has gone: EPIPE, or Windows' EINVAL
    (bpo-19612)."""
    return e.errno in (errno.EPIPE, errno.EINVAL)


def _close_pipe(stream) -> None:
    try:
        stream.close()
    except OSError as e:    # the flush into a pipe its reader left, which has said why on its own
        if not _pipe_left(e):
            raise


def restore_database(reader: BackupReader, target: PgTarget, *, manifest: Optional[dict] = None,
                     replace: bool = False, progress: Optional[ProgressFn] = None,
                     file_size: Optional[int] = None,
                     identity_sink: Optional[Callable[[str, bytes], None]] = None,
                     before_swap: Optional[Callable[[], None]] = None,
                     machine: Optional[dict] = None, place=None) -> dict:
    """Rebuild `target.dbname` from an unlocked reader.

    One restore of a database at a time: `place` is hold_restore's session of
    a caller that asked before this, closed here; without one it is asked for
    here, before anything is touched (RestoreAtWork beside another).

    The dump lands in `<dbname>__restore` first; only a complete, migrated
    restore is swapped into place, so a failure half-way leaves the node's
    database untouched. A database that holds own data is replaced only
    with `replace=True`, and then kept as `<dbname>__previous` (one copy —
    the next restore drops the older one); a fresh database is dropped.

    `identity_sink(relative path, bytes)` receives the identity members as
    they stream by (they follow the dump); `write_identity` applies them, in
    `before_swap`: the swap is a restore's last act, so one that is cut and
    finished by the node's next start (settle_swap) left nothing out. Room for
    the restored database is asked before anything is made (Refused).

    Before the swap the restored database is fitted to this machine
    (fit_to_machine; `machine` is machine_facts of it, the replaced
    database's machine_state read first): `result["fit"]`, its `notes`
    what the caller shows the person.

    `progress` hears the phases as they begin: `preparing` (`up_to_minutes`,
    what it may take here), `restoring` (`bytes` of `total` handed over;
    `done` once, at the data's end), `building` for every item pg_restore
    starts after the data (`kind`, `name`, `n` of `of`), `migrating`,
    `swapping` — each with `elapsed`, the seconds since the restore began.
    The items are said from a second thread (the reader of pg_restore's
    lines), in one order with the rest; what `progress` raises there ends
    the restore with that error."""
    progress = progress or (lambda *_a, **_k: None)
    started = time.monotonic()
    manifest = manifest or reader.read_manifest()
    check_compatible(manifest)
    if not target.admin_user:
        target.admin_user, target.admin_password = target.user, target.password

    admin = place or hold_restore(target)
    staging, previous = _staging(target.dbname), _previous(target.dbname)
    kept_previous: Optional[str] = None
    exists = had_data = False
    try:
        exists = _db_exists(admin, target.dbname)
        if not exists:
            settled = settle_swap(target, again=True)
            if settled is not None:
                logger.warning(settled.words)
                exists = True
        held = None
        if exists:
            probe = target.reach()
            try:
                had_data = has_own_data(probe)
                held = machine_state(probe)
            finally:
                probe.rollback()
                probe.close()
            if had_data and not replace:
                raise Refused(f"database {target.dbname} already holds this node's data "
                              "— restoring replaces it (pass --replace / confirm)")

        _room_to_restore(admin, manifest, file_size, staging)
        _drop_database(admin, staging)
        _create_database(admin, staging, target.user)
        _say_of(admin, staging, _FILLING)
        stage_admin = target.connect(staging, admin=True)
        stage_admin.autocommit = True
        try:
            with stage_admin.cursor() as cur:
                for ext in (manifest.get("database") or {}).get("extensions") or []:
                    cur.execute(sql.SQL("CREATE EXTENSION IF NOT EXISTS {}").format(sql.Identifier(ext)))
        finally:
            stage_admin.close()

        cmd = [target.tool("pg_restore"), "-h", target.host, "-p", str(target.port),
               "-U", target.user, "-d", staging, "--no-owner", "--no-privileges",
               "--no-comments", "--exit-on-error", "--verbose"]
        env = _untranslated(target.tool_env())
        session = _build_session(target, staging)
        # Said before the first byte, from the session the server took: the
        # bound is the row's where its index builds run as the row asks
        progress("preparing", up_to_minutes=restore_up_to(file_size, refused=session is None)
                 if file_size else None)
        if session:
            env["PGOPTIONS"] = " ".join([env.get("PGOPTIONS", ""),
                                         *(f"-c {name}={value}" for name, value in session.items())]).strip()
        report = _RestoreReport(progress, reader, file_size, started)
        report.data()
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                                **_spawn_kwargs(False))
        said = threading.Thread(target=report.read, args=(proc,), daemon=True, name="restore-said")
        said.start()
        lister: Optional[subprocess.Popen] = None
        dump_seen = False
        identity_seen: List[str] = []
        try:
            for member in reader.remaining_members():
                if member.name == DB_MEMBER:
                    dump_seen = True
                    lister = _list_contents([target.tool("pg_restore"), "-l"], _untranslated(target.tool_env()),
                                            report)
                    last_report = time.monotonic()
                    for block in member.chunks():
                        # said before its block goes: once the last block is
                        # written, the data's end is pg_restore's to say
                        now = time.monotonic()
                        if now - last_report >= SAY_BYTES_EVERY:
                            last_report = now
                            report.data()
                        if lister is not None:
                            try:
                                lister.stdin.write(block)
                            except OSError:     # it has read the contents and gone
                                _close_pipe(lister.stdin)
                                lister = None
                        try:
                            proc.stdin.write(block)
                        except OSError as e:
                            # pg_restore stopped reading: its own error, or
                            # the reader's, is the restore's
                            if not _pipe_left(e):
                                raise
                            break
                    _close_pipe(proc.stdin)
                    if lister is not None:
                        _close_pipe(lister.stdin)
                    rc = proc.wait()
                    said.join()
                    if report.failure is not None:
                        raise report.failure
                    if rc != 0:
                        raise BackupError(f"pg_restore failed (exit {rc}): {report.said_error()}")
                    report.data_end()
                elif member.name.startswith(IDENTITY_PREFIX):
                    rel = member.name[len(IDENTITY_PREFIX):]
                    if not identity_member(rel):
                        raise Tampered(f"backup member {member.name[:200]!r} is no file of the "
                                       "identity folder")
                    data = member.read()
                    identity_seen.append(rel)
                    if identity_sink is not None:
                        identity_sink(rel, data)
                else:
                    raise Tampered(f"unexpected member {member.name}")
            if not dump_seen:
                raise Tampered("the backup has no database dump")
        except BaseException:
            for child in (proc, lister):
                if child is not None and child.poll() is None:
                    child.kill()
                    child.wait()
            for child in (proc, lister):
                if child is not None:
                    _close_pipe(child.stdin)
            said.join()             # nothing of its steps said after the failure
            raise

        progress("migrating", elapsed=time.monotonic() - started)
        from desktop import db_init
        app_conn = target.connect(staging)
        app_conn.autocommit = False
        try:
            applied = db_init.apply_migrations(app_conn)
            db_init.complete_dump_tables(app_conn)
            fit = fit_to_machine(app_conn, manifest, machine, held)
            app_conn.commit()
        finally:
            app_conn.close()
        # A new database starts from PostgreSQL's defaults; what only the
        # cluster administrator takes from PUBLIC is taken here.
        admin_conn = target.connect(staging, admin=True)
        admin_conn.autocommit = True
        try:
            with admin_conn.cursor() as cur:
                db_init.revoke_large_object_creation(cur)
        finally:
            admin_conn.close()

        if before_swap is not None:
            before_swap()
        progress("swapping", elapsed=time.monotonic() - started)
        with admin.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock(%s)", (SWAP_LOCK_KEY,))
        _say_whole(admin, staging, had_data)
        if exists:
            if had_data:
                _drop_database(admin, previous)
                _rename_database(admin, target.dbname, previous)
                kept_previous = previous
            else:
                _drop_database(admin, target.dbname)
        _rename_database(admin, staging, target.dbname)
    except BaseException:
        # Leave the node exactly as it was, read off the server: the original
        # back under its name if the swap had moved it, then the staging copy
        # gone. A fresh database the swap had dropped is not to be had back,
        # and where the server refuses either there is no telling: the
        # restored one stays then, for the node's next start (settle_swap).
        try:
            moved = exists and not _db_exists(admin, target.dbname)
            if moved and had_data:
                _rename_database(admin, previous, target.dbname)
            if had_data or not moved:
                _drop_database(admin, staging)
        except psycopg2.Error as e:
            logger.error("after a failed restore %s, %s and %s were left as they are, for the next start "
                         "to settle: %s", target.dbname, previous, staging, e)
        raise
    finally:
        admin.close()
    logger.info("restored %s from backup of %s (%s); %d migration(s) applied; previous=%s; "
                "machine %s, markers removed %s, settings kept here %s, reset %s, HQPlayers unaddressed %s",
                target.dbname, manifest["node"]["username"], manifest["created_at"],
                applied, kept_previous, fit["machine"], fit["markers"], fit["settings_kept"],
                fit["settings_reset"], [u["id"] for u in fit["hqp_unaddressed"]])
    return {"database": target.dbname, "previous": kept_previous,
            "migrations_applied": applied, "identity_files": identity_seen,
            "manifest": manifest, "fit": fit, "elapsed": time.monotonic() - started}


def _subject(data: bytes) -> str:
    """The key an identity document in a backup names, "" for none."""
    try:
        doc = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return ""
    return str(doc.get("pubkey", "")).lower() if isinstance(doc, dict) else ""


def write_identity(identity_dir: Path, files: Dict[str, bytes], *, backup_key: str,
                   live_key: str) -> dict:
    """What a restore writes of the backup's identity members — the identity
    is brought first (an identity file, or the account made with its pair),
    so a restore only fills in what the folder lacks of it, and only from a
    backup of the node's live key `live_key`: that key's certificate and
    proof where the folder holds none of this key (the one writer,
    node_identity.write_identity_document, moves another key's aside), and
    the retired identities the backup's info lists and the node's does not
    (merge_archive). The node's info, documents and `.api_secret` stay. A
    backup of a retired key restores the database alone: its documents are
    a retired identity's. Nothing is written unless every name is a file of
    the identity folder (identity_path)."""
    targets = {rel: identity_path(identity_dir, rel) for rel in files}
    written: List[str] = []
    retired = 0
    if backup_key.lower() == live_key.lower():
        live_key = live_key.lower()
        for rel in sorted(DOCUMENT_FILES & set(files)):
            path = targets[rel]
            held = _subject(path.read_bytes()) if path.exists() else ""
            if _subject(files[rel]) == live_key and held != live_key:
                write_identity_document(identity_dir, rel, files[rel], live_key)
                written.append(rel)
        retired = merge_archive(identity_dir, files)
    return {"files": written, "retired_added": retired}


def merge_archive(identity_dir: Optional[Path], files: Dict[str, bytes]) -> int:
    """Union of rotation records — a restore's and a merge's: every retired
    identity the backup's node_info.json lists and this node's does not gets
    its archive directory (the notice, the certificate, the proof — a backup
    carries no key) and its entry. Nothing happens without a live
    node_info.json to list them in. An entry whose
    `dir` is no archive's name (ARCHIVE_DIR) is not taken, and a file goes
    nowhere but its archive (identity_path). Returns how many were added."""
    if identity_dir is None or "node_info.json" not in files:
        return 0
    live_path = identity_dir / "node_info.json"
    if not live_path.exists():
        return 0
    live = json.loads(live_path.read_text(encoding="utf-8"))
    theirs = json.loads(files["node_info.json"].decode("utf-8"))
    known = {str(e.get("public_key_hex", "")).lower() for e in live.get("previous", [])}
    known.add(str(live.get("public_key_hex", "")).lower())
    added = 0
    for entry in theirs.get("previous", []):
        pub = str(entry.get("public_key_hex", "")).lower()
        if not pub or pub in known or not ARCHIVE_DIR.fullmatch(str(entry.get("dir", ""))):
            continue
        prefix = f"{PREVIOUS_DIRNAME}/{entry['dir']}/"
        for rel, data in files.items():
            if rel.startswith(prefix):
                path = identity_path(identity_dir, rel)
                path.parent.mkdir(parents=True, exist_ok=True)
                if not path.exists():
                    write_whole(path, data, mode=0o644)
        live.setdefault("previous", []).append(entry)
        known.add(pub)
        added += 1
    if added:
        live["previous"].sort(key=lambda e: str(e.get("retired_at", "")))
        write_info(identity_dir, live)
        logger.info("identity archive: %d retired identit%s added from the backup",
                    added, "y" if added == 1 else "ies")
    return added


# ---------------------------------------------------------------------------
# Inspect + selftest
# ---------------------------------------------------------------------------

def inspect_file(path: Path, seeds: Optional[List[bytes]] = None) -> dict:
    """Header facts, plus the manifest when the seeds this node holds are
    given (BackupReader.unlock_with_seeds)."""
    out = {"path": str(path), "size": path.stat().st_size}
    with open(path, "rb") as fp:
        reader = BackupReader(fp)
        out["node"] = reader.node
        out["created_at"] = reader.created_at
        if seeds is not None:
            reader.unlock_with_seeds(seeds)
            out["manifest"] = reader.read_manifest()
    return out


def selftest(target: PgTarget, *, test_db: str, identity_dir: Optional[Path],
             username: str, out_dir: Optional[Path] = None,
             keep: bool = False, log: Callable[[str], None] = print) -> bool:
    """Dump this node → restore into `test_db` → compare every table's rows
    with the manifest → drop the test database. Returns True when every
    count matches. The schema-migration ledger is compared separately: a
    restore under newer code legitimately grows it, and `user_settings` by
    what the restore's fit did (the dump markers it removed: the copy is
    restored as onto the machine that made it). The file is keyed on a
    throwaway seed: it tests the format and the drivers, never the node's
    key, and opens nowhere once the run ends."""
    seed = os.urandom(SEED_LEN)
    machine = {"id": os.urandom(16).hex(), "platform": sys.platform, "runtime": "selftest"}
    out_dir = out_dir or Path(tempfile.mkdtemp(prefix="sautium-selftest-"))
    t0 = time.monotonic()
    log(f"[selftest] backing up {target.dbname} → {out_dir}")

    def show(phase, **f):
        if phase in ("dumping", "restoring") and f.get("bytes") is not None:
            mb = f["bytes"] / 1e6
            total = f.get("total")
            log(f"[selftest] {phase} {mb:,.0f} MB" + (f" / {total / 1e6:,.0f} MB" if total else ""))
        elif phase == "building":
            if f["n"] == 1:
                log(f"[selftest] {restore_step(f['kind'])}: {f.get('of') or '?'}")
        else:
            log(f"[selftest] {phase}")

    result = create_backup(out_dir, target=target, seed=seed, username=username,
                           identity_dir=identity_dir, machine=machine, progress=show)
    path = result["path"]
    log(f"[selftest] backup {path.name}: {result['size'] / 1e6:,.0f} MB in {time.monotonic() - t0:,.0f} s")

    test_target = PgTarget(host=target.host, port=target.port, dbname=test_db,
                           user=target.user, password=target.password,
                           admin_user=target.admin_user, admin_password=target.admin_password,
                           maintenance_db=target.maintenance_db, pg_bin=target.pg_bin)
    identity: Dict[str, bytes] = {}
    with closing(hold_restore(test_target)) as place, open(path, "rb") as fp:
        # A test database left by an earlier --keep is dropped outright — the
        # "kept as __previous" courtesy is for a node's own database, not a copy.
        _drop_database(place, test_db)
        _drop_database(place, test_db + "__previous")
        t1 = time.monotonic()
        reader = BackupReader(fp)
        reader.unlock_with_seeds([seed])
        manifest = reader.read_manifest()
        restored = restore_database(reader, test_target, manifest=manifest, replace=True,
                                    progress=show, file_size=path.stat().st_size,
                                    identity_sink=identity.__setitem__, machine=machine, place=place)
    log(f"[selftest] restored into {test_db} in {time.monotonic() - t1:,.0f} s "
        f"({restored['migrations_applied']} newer migration(s) applied)")

    ok = True
    conn = test_target.connect()
    try:
        got = table_counts(conn, own_tables(conn))
    finally:
        conn.close()
    expected = dict(manifest["database"]["tables"])
    fit = restored["fit"]
    if fit["settings_delta"]:
        log(f"[selftest] user_settings: {fit['settings_delta']:+d} by the restore's fit "
            f"(dump markers removed: {', '.join(fit['markers']) or 'none'})")
        expected["user_settings"] = expected.get("user_settings", 0) + fit["settings_delta"]
    for table in sorted(set(expected) | set(got)):
        e, g = expected.get(table), got.get(table)
        if table == "_schema_migrations":
            if g != e:
                log(f"[selftest] {table}: {e} → {g} (newer migrations recorded)")
            continue
        if e != g:
            ok = False
            log(f"[selftest] MISMATCH {table}: manifest {e} restored {g}")
    if manifest["identity_files"] != sorted(identity):
        ok = False
        log(f"[selftest] MISMATCH identity files: {manifest['identity_files']} vs {sorted(identity)}")
    log(f"[selftest] {len(expected)} tables compared — {'OK' if ok else 'FAILED'}")

    if not keep:
        admin = test_target.connect(test_target.maintenance_db, admin=True)
        admin.autocommit = True
        try:
            _drop_database(admin, test_db)
        finally:
            admin.close()
        path.unlink(missing_ok=True)
        log(f"[selftest] dropped {test_db}, removed {path.name}")
    return ok
