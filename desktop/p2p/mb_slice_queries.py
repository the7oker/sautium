"""
P2P MB dump slice queries — facts, not verdicts.

A dump-holding node answers a batch of artist names with raw mb_* table rows:
every exact/alias/unaccent name match (all namesakes — the slice is a CLOSED
WORLD per queried name) plus each matched artist's full discography subtree.
The requester inserts the rows into its own mb_* tables, after which the
existing canon pipeline (content resolve, editions, phantom, AI tier) runs
unchanged against the partial local dump. No trigram fuzzy on the serve path —
recall lost to variant spellings is the accepted cost of keeping volunteer
dump nodes cheap (every probe here is an indexed exact lookup).

Framework-agnostic like sync_queries: functions take a psycopg2 connection.
"""

import gzip
import hashlib
import ipaddress
import json
import logging
import os
import re
import threading
import time
import unicodedata
from collections import deque
from datetime import date, datetime
from typing import Optional
from urllib.parse import urlsplit
from uuid import UUID, uuid5

logger = logging.getLogger(__name__)

# Mirrors backend/mb_dump_load.py MB_LOAD_LOCK_KEY — the full-dump loader holds
# this advisory lock EXCLUSIVE for its whole pass over the tables; slice reads
# and writes take it SHARED — never beside a load, never in a canon run's way.
MB_LOAD_LOCK_KEY = 0x6D626C64

MAX_NAMES_PER_REQUEST = 50

# The groups the "Missing albums" shelf shows (backend/discography.py), and so
# those whose absence makes an answered name asked again (outdated_names):
# singles add too much noise (pre-release duplicates of album tracks), and a
# secondary type here is no part of the artist's core studio discography.
# `Soundtrack` is deliberately not one: an artist-credited film score is a
# first-class studio release.
SHELF_PRIMARY = frozenset({"Album", "EP"})
SHELF_NOT_SECONDARY = frozenset({
    "Compilation", "Live", "Remix", "DJ-mix", "Mixtape/Street",
    "Demo", "Interview", "Audiobook", "Spokenword", "Field recording",
})

# What one received blob may inflate to: TABLE_ROW_LIMITS keep an honest
# subtree near 30 MB raw at its largest (one prolific artist, measured), and
# the author's bytes are inflated before their signature can be checked. A
# dump node builds nothing larger: no requester would take it.
BLOB_RAW_MAX = 64 * 1024 * 1024

# What a dump node builds a slice for: a name of at most NAME_MAX_CHARS with
# no control character, and not one of MB's special-purpose artists
# ([unknown], [traditional], Various Artists…), whose subtree is every record
# on Earth — the requester never asks for those (pending_slice_names). Any
# other name in a request is `missing` in the answer.
NAME_MAX_CHARS = 255
_SPECIAL_PURPOSE = re.compile(r"^\[.*\]$|^various artists$")

# A dump node's builds, node-wide: BUILD_CONCURRENCY at once and
# BUILDS_PER_MINUTE in any minute, a quarter of those for any one requester;
# a miss past either is `missing` for that answer, and the requester asks
# elsewhere or later. A stored blob is served whatever the budget. Per match
# set (the matched artist ids, `match_key`) one subtree is built and at most
# VARIANTS_PER_MATCH spellings are kept; any other spelling is cut from that
# stored subtree and served unkept, and a zero-match is served signed and
# never kept.
BUILD_CONCURRENCY = 2
BUILDS_PER_MINUTE = 120
VARIANTS_PER_MATCH = 4

# The blobs one answer carries, in their base64 bytes: under the 128 MiB a
# requester reads (desktop/api_client._PEER_BOUNDS) with room for one blob
# at the largest a build makes, so an honest batch of prolific names is cut,
# never refused whole. One name_key is answered once per request. What is cut
# is `missing`, and the requester asks for it again.
ANSWER_MAX_BYTES = 16 * 1024 * 1024

# Oversized-artist guard: a prolific matched set (think "Mozart" namesakes) can
# explode the release/track walk. Responses carry a `truncated` list so the
# requester logs the gap; imperfect canon is an accepted compromise.
TABLE_ROW_LIMITS = {
    "mb_release": 100_000,
    "mb_medium": 150_000,
    "mb_track": 300_000,
    "mb_recording": 300_000,
}

# Wire-format source of truth, shared by the serving side (SELECT column list)
# and the importer (INSERT column list + response validation). Column order
# mirrors desktop/migrations/001_initial.sql / MB CreateTables.sql. The
# importer must never build SQL from server-sent identifiers — only from this
# constant.
SLICE_TABLES = {
    "mb_area": [
        "id", "gid", "name", "type", "edits_pending", "last_updated",
        "begin_date_year", "begin_date_month", "begin_date_day",
        "end_date_year", "end_date_month", "end_date_day", "ended", "comment",
    ],
    "mb_artist": [
        "id", "gid", "name", "sort_name",
        "begin_date_year", "begin_date_month", "begin_date_day",
        "end_date_year", "end_date_month", "end_date_day",
        "type", "area", "gender", "comment", "edits_pending", "last_updated",
        "ended", "begin_area", "end_area",
    ],
    "mb_artist_alias": [
        "id", "artist", "name", "locale", "edits_pending", "last_updated",
        "type", "sort_name",
        "begin_date_year", "begin_date_month", "begin_date_day",
        "end_date_year", "end_date_month", "end_date_day",
        "primary_for_locale", "ended",
    ],
    "mb_artist_credit": [
        "id", "name", "artist_count", "ref_count", "created",
        "edits_pending", "gid",
    ],
    "mb_artist_credit_name": [
        "artist_credit", "position", "artist", "name", "join_phrase",
    ],
    "mb_release_group_primary_type": [
        "id", "name", "parent", "child_order", "description", "gid",
    ],
    "mb_release_group_secondary_type": [
        "id", "name", "parent", "child_order", "description", "gid",
    ],
    "mb_release_group": [
        "id", "gid", "name", "artist_credit", "type", "comment",
        "edits_pending", "last_updated",
    ],
    "mb_release_group_secondary_type_join": [
        "release_group", "secondary_type", "created",
    ],
    "mb_release": [
        "id", "gid", "name", "artist_credit", "release_group", "status",
        "packaging", "language", "script", "barcode", "comment",
        "edits_pending", "quality", "last_updated",
    ],
    "mb_release_country": [
        "release", "country", "date_year", "date_month", "date_day",
    ],
    "mb_release_unknown_country": [
        "release", "date_year", "date_month", "date_day",
    ],
    "mb_medium": [
        "id", "release", "position", "format", "name", "edits_pending",
        "last_updated", "track_count", "gid",
    ],
    "mb_track": [
        "id", "gid", "recording", "medium", "position", "number", "name",
        "artist_credit", "length", "edits_pending", "last_updated",
        "is_data_track",
    ],
    "mb_recording": [
        "id", "gid", "name", "artist_credit", "length", "comment",
        "edits_pending", "last_updated", "video",
    ],
    # URL relationships, Bandcamp only (the author's cut, whatever its dump
    # keeps beside them) — the phantom album's Buy link, resolved
    # offline on the requester. v3.
    "mb_url": ["id", "gid", "url", "edits_pending", "last_updated"],
    "mb_l_artist_url": [
        "id", "link", "entity0", "entity1", "edits_pending", "last_updated",
        "link_order", "entity0_credit", "entity1_credit",
    ],
    "mb_l_release_url": [
        "id", "link", "entity0", "entity1", "edits_pending", "last_updated",
        "link_order", "entity0_credit", "entity1_credit",
    ],
    # A matched Group's or Choir's voice facts (VOICE-BUILD, v4 receipts):
    # its member-of-band relations, its own singers' vocal credits on the
    # recordings this blob carries, the links and the attributes they name —
    # what mb_artist_voice reads besides the vocal attribute tree, which no
    # blob carries: 001 ships it (mb_link_attribute_type), so no author can
    # move a voice type from lead to background on every node at once.
    "mb_link": [
        "id", "link_type", "begin_date_year", "begin_date_month", "begin_date_day",
        "end_date_year", "end_date_month", "end_date_day", "attribute_count",
        "created", "ended",
    ],
    "mb_link_attribute": ["link", "attribute_type", "created"],
    "mb_l_artist_artist": [
        "id", "link", "entity0", "entity1", "edits_pending", "last_updated",
        "link_order", "entity0_credit", "entity1_credit",
    ],
    "mb_l_artist_recording": [
        "id", "link", "entity0", "entity1", "edits_pending", "last_updated",
        "link_order", "entity0_credit", "entity1_credit",
    ],
    "mb_tag": ["id", "name", "ref_count"],
    "mb_artist_tag": ["artist", "tag", "count", "last_updated"],
    "mb_release_group_tag": ["release_group", "tag", "count", "last_updated"],
}

# The voice subtree's links, as the dump loader keeps them
# (mb_dump_load._ROW_FILTERS reads these): artist–recording "vocal"
# and "member of band".
VOICE_LINK_TYPES = (149, 103)

# Type dictionaries: tiny, shipped whole in every response (idempotent on import).
_DICT_TABLES = ("mb_release_group_primary_type", "mb_release_group_secondary_type")

# The one store a Buy button opens (docs/design/PHANTOM-DISCOVERY.md D5): a
# Bandcamp shop's own page. daily.bandcamp.com is editorial, bare
# bandcamp.com is the site itself. The rule for every shop page this node
# keeps — the dump loader's (backend/mb_dump_load), a slice's author and its import, the Buy resolver's
# (backend/routers/albums._buy_link).
BANDCAMP_PAGE = r"^https?://(?!daily\.)[a-z0-9-]+\.bandcamp\.com/"
_BANDCAMP_PAGE = re.compile(BANDCAMP_PAGE, re.IGNORECASE)


def bandcamp_page(url) -> bool:
    return isinstance(url, str) and _BANDCAMP_PAGE.match(url) is not None


class DumpBusy(Exception):
    """A full dump load is in progress on the serving node — retry later."""


# ---------------------------------------------------------------------------
# Authorship receipt — PER ARTIST (v2, Валерій's design)
# ---------------------------------------------------------------------------
# The slice content is public MB data — it is NOT signed per row. What IS
# signed is one artist's whole subtree: an Ed25519 signature by the DUMP
# node over the canonical per-name blob. v1 signed the whole batch
# response, which welded the signature to one transport exchange — a
# replica could not re-serve a single name without replaying the entire
# original batch byte-for-byte. Per-name signatures align the signing
# grain with the data grain (pending_slice_names, mb_slice_fetches and
# the closed-world rule are all per name already), so the ORIGINAL
# author's signature travels with each name through any number of
# replicas, verified independently by every hop. dump_version and the
# name key live inside the signed bytes — a slice of one dump version
# cannot impersonate another, and a blob signed for one name cannot be
# served under a different one.

# Domain-separation prefix — a receipt signature can never be replayed as
# a chat/sync/birth signature and vice versa. v2 = per-name grain; v3
# (2026-09-17) = the url subtree rides in the blob (SLICE_TABLES mb_url,
# mb_l_artist_url, mb_l_release_url). The bump is deliberate: a v2 blob is
# a signed statement WITHOUT those tables, and a signed hole closes a name
# for good on the requester — so a v3 requester must not verify one.
# Migration 016 empties every node's blob cache and provenance log.
# v4 (2026-12-10, VOICE-BUILD) = a matched group's voice subtree rides in the
# blob (mb_link, mb_link_attribute, mb_l_artist_artist,
# mb_l_artist_recording), for the same reason: a v3 blob is a signed
# statement that a group has no singers. Migration 105 empties every node's
# blob cache and provenance log.
RECEIPT_CONTEXT = b"sautium-mb-slice-v4:"
# Protocol v4 (2026-11-07), apart from the receipt's context: any dump holder
# may author slices, so an entry carries its author's birth certificate
# (author_cert, and author_proof for `pow`); the signed bytes are the
# receipt's. A node passes a blob on only once its own check
# against MusicBrainz ran (desktop/p2p/slice_checks.py). v5 (2026-12-10,
# VOICE-BUILD) with the v4 receipts: a node not yet updated answers v4, and
# its whole answer is set aside at once rather than refused name by name.
PROTOCOL_VERSION = 5


def name_key(name: str) -> str:
    """The per-name identity key of a slice: its blob, its ledger row
    (mb_slice_fetches), its index rows and clashes are all keyed by it."""
    return (name or "").strip().lower()


def name_blob(name: str, slice_one: dict) -> bytes:
    """Canonical bytes of ONE artist's slice — what the dump node signs
    and every recipient hashes to verify.

    Rows are sorted by their JSON form inside each table: _fetch carries
    no ORDER BY, and Postgres row order is an implementation detail that
    must never leak into a signature. Stored VERBATIM (gzipped) by
    recipients — re-serving hands back these exact bytes, so no
    re-serialization contract with the database is ever needed."""
    core = {
        "name_key": name_key(name),
        "dump_version": slice_one.get("dump_version"),
        "artists_matched": slice_one.get("artists_matched"),
        "truncated": sorted(slice_one.get("truncated") or []),
        "tables": {
            t: sorted(
                (json.dumps(r, sort_keys=True, separators=(",", ":"),
                            ensure_ascii=False) for r in rows),
            )
            for t, rows in (slice_one.get("tables") or {}).items()
        },
    }
    return json.dumps(core, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def receipt_message_for(blob: bytes) -> bytes:
    """The exact bytes the dump node signs / every recipient verifies."""
    return RECEIPT_CONTEXT + hashlib.sha256(blob).digest()


def servable_name(name: str) -> bool:
    """A name a slice is served for (NAME_MAX_CHARS, no control character
    nor lone surrogate — no text an answer can carry —, not a
    special-purpose artist)."""
    n = name.strip()
    return (0 < len(n) <= NAME_MAX_CHARS
            and not any(unicodedata.category(c) in ("Cc", "Cs") for c in n)
            and not _SPECIAL_PURPOSE.match(n.lower()))


def match_key(artist_ids) -> str:
    """The key of what a slice covers — its matched artist ids. Names that
    fold to one match set (case, spacing, accents, "&"/"and", MB's
    punctuation) share it, whatever their spelling."""
    return hashlib.sha256(",".join(str(i) for i in sorted(artist_ids)).encode()).hexdigest()


class BuildBudget:
    """A dump node's slice builds, node-wide (both families keep one each):
    at most `concurrency` at once and `per_minute` in any minute, of which
    a quarter at most for any one requester — one address never spends the
    minute for the rest. Only a build that found something counts against
    the minute: a name or an id nothing matches costs a few index probes,
    and the slice request windows bound those. admit() never waits — a
    build past the budget is a miss in that answer."""

    def __init__(self, concurrency: int, per_minute: int):
        self._slots = threading.BoundedSemaphore(concurrency)
        self._lock = threading.Lock()
        self._times: deque = deque()         # (when, requester) of each counted build
        self._by: dict = {}                  # requester -> its counted builds in the minute
        self._per_minute = per_minute
        self._per_requester = max(1, per_minute // 4)

    def admit(self, requester: Optional[str]) -> bool:
        """`requester` None: one that stands for many (a shared address),
        bounded by the minute's total alone."""
        now = time.monotonic()
        with self._lock:
            while self._times and now - self._times[0][0] >= 60:
                _, who = self._times.popleft()
                if who is None:
                    continue
                if self._by[who] == 1:
                    del self._by[who]
                else:
                    self._by[who] -= 1
            if (len(self._times) >= self._per_minute
                    or (requester is not None
                        and self._by.get(requester, 0) >= self._per_requester)):
                return False
        return self._slots.acquire(blocking=False)

    def done(self, requester: Optional[str], counted: bool) -> None:
        if counted:
            with self._lock:
                self._times.append((time.monotonic(), requester))
                if requester is not None:
                    self._by[requester] = self._by.get(requester, 0) + 1
        self._slots.release()


_builds = BuildBudget(BUILD_CONCURRENCY, BUILDS_PER_MINUTE)


# Sautium UUID v5 namespace — mirrors backend/uuid_utils.py (desktop must not
# import the backend package; the constant is fixed by design).
_SAUTIUM_NAMESPACE = UUID("adc1ec0b-2c81-5e26-9938-a369c6f7a5e1")


def addr_uuid(url_or_addr: str) -> str:
    """UUID v5 of the peer HOST (scheme/port stripped), per the project
    formula uuid5(NS, "node_addr:{host}") — deterministic on every node, so
    ban/evidence correlation across nodes stays possible. Pseudonymized
    address for ban lists: the ban anchor is the pubkey (proven by receipts);
    the address id catches a banned key returning under a fresh identity from
    the same place. An IPv4 is enumerable from it by design — uniform
    storage, not privacy. Collisions are irrelevant at this population and
    fail open (a collided ban just skips one more peer).

    A bare IP — what scope["client"] / request.remote carry — bypasses the
    URL parser: unbracketed IPv6 reads as host "2001" ("2001:db8::1") or as
    no host at all ("::1"), which folded every IPv6 peer into one token in
    the identity registry while contact_log kept them apart. Same lowercase
    raw string as contact_log.addr_ids, so both tables agree."""
    from desktop.p2p.addrs import canon_host
    try:
        ipaddress.ip_address(url_or_addr)
        host = url_or_addr
    except ValueError:
        s = url_or_addr if "://" in url_or_addr else "//" + url_or_addr
        host = urlsplit(s).hostname or ""
    # canon_host: IPv6 has many spellings of one address (2a00:0DB8::1 =
    # 2a00:db8::1 = [2a00:db8::1]) — hashing the raw string would fan one
    # peer into several pseudonyms. v4 strings pass through unchanged.
    return str(uuid5(_SAUTIUM_NAMESPACE, f"node_addr:{canon_host(host)}"))


# ---------------------------------------------------------------------------
# Capability (is THIS node a dump holder?)
# ---------------------------------------------------------------------------

def dump_dir() -> str:
    """Replicates backend/mb_dump_load.py path resolution (desktop must not
    import the backend package)."""
    here = os.path.dirname(os.path.abspath(__file__))
    return os.environ.get("MB_DUMP_DIR") or os.path.normpath(
        os.path.join(here, "..", "..", "data", "mbdump"))


def dump_version_file():
    """The VERSION marker content, or None. Stamped only by a successful FULL
    dump load — slice imports never create it, so a slice-holding node can
    never advertise itself as a dump holder."""
    try:
        with open(os.path.join(dump_dir(), "VERSION")) as f:
            return f.read().strip() or None
    except OSError:
        return None


# Full-load completion marker, written by the loader INTO THE DATABASE.
# Neither the VERSION file nor mb_artist rows alone prove a full dump on
# this DSN: the file is filesystem-local and SHARED between runtimes on a
# dev host (Docker stamps it through the repo bind-mount while the
# launcher's PG stays empty), and P2P slice imports populate mb_artist on
# dump-less nodes. Either alone let a slice-partial world advertise itself
# as a full dump and answer interactive search with "not found" for every
# name it never saw (observed live: 'sade' on a slice-holding node).
DB_VERSION_KEY = "musicbrainz.db_version"
# A full load this node began and has not ended: {"version", "sha256": {archive:
# its checksum}}, written under the load lock before the first COPY, deleted in
# the marker's transaction (mb_dump_load). While it stands with nobody at the
# lock the load was cut — the machine switched off — and the catalogue is half
# one version, half another.
LOADING_KEY = "musicbrainz.load_under_way"

# Every wire table populated, in one round trip. A dump node serves only
# when it holds EVERY table the wire format names: a dump loaded before a
# table joined SLICE_TABLES (the url tables, 2026-09-17) would otherwise
# sign slices with a hole in them, and a signed hole closes a name for good
# on the requester. Until the loader adds the missing tables
# (mb_dump_load.download_and_load loads just those) the node is a replica:
# it re-serves what it cached and advertises no dump.
_WIRE_TABLES_POPULATED_SQL = "SELECT " + " AND ".join(
    f"EXISTS (SELECT 1 FROM {t})" for t in SLICE_TABLES)


def dump_held(conn):
    """Dump version string if the loader's marker is here: this node holds a
    full load, so it asks no peer for slices, imports none and a rebuild
    never empties its catalogue — whether or not every wire table is
    populated yet. A dump loaded before a table joined the wire format
    serves nothing until its Update (local_dump_available) and stays a dump
    node meanwhile: taken for a requester, it would import other authors'
    rows into its catalogue and sign them later as its own builds."""
    with conn.cursor() as cur:
        cur.execute("SELECT value FROM user_settings WHERE key = %s",
                    (DB_VERSION_KEY,))
        row = cur.fetchone()
    return row[0] if row and row[0] else None


def local_dump_available(conn):
    """Dump version string if this node holds a COMPLETED full load on this
    DSN with every wire table populated (serve-slices / serve-search
    authority), else None. The in-DB marker is the per-DSN truth; populated wire tables are
    the sanity check that the data is all there and was not dropped
    underneath it. A load that was cut (LOADING_KEY) left two versions in
    one catalogue: nothing is signed from it until that load is finished."""
    with conn.cursor() as cur:
        cur.execute("""SELECT value FROM user_settings WHERE key = %s
                          AND NOT EXISTS (SELECT 1 FROM user_settings WHERE key = %s)""",
                    (DB_VERSION_KEY, LOADING_KEY))
        row = cur.fetchone()
        version = row[0] if row else None
        if not version:
            return None
        cur.execute(_WIRE_TABLES_POPULATED_SQL)
        if not cur.fetchone()[0]:
            return None
    return version


# ---------------------------------------------------------------------------
# Serving side
# ---------------------------------------------------------------------------

def _ser(v):
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, UUID):
        return str(v)
    return v


# MB's style guide stores apostrophes as U+2019 and hyphens as U+2010, and a
# letter with its mark as one code point where there is one, while library
# tags use ASCII and some hold the mark apart.
_MB_PUNCT = str.maketrans({"'": "’", "`": "’", "´": "’",
                           "-": "‐"})


def mb_spelling(name: str) -> str:
    """`name` as MusicBrainz writes one (_MB_PUNCT, NFC, whitespace
    collapsed) — composed, or f_unaccent would take "й" for "и"."""
    return " ".join(unicodedata.normalize("NFC", name).translate(_MB_PUNCT).split())


def clean_artist_name(name: str) -> str:
    """A tag's artist as the canon reads it (canon.identity): trailing
    separators, placeholders and whitespace artifacts off. Here, because a
    node without the dump asks the other nodes for the names the canon looks
    up (pending_slice_names)."""
    # Collapse multiple spaces
    name = re.sub(r'\s{2,}', ' ', name)
    # Remove placeholder suffixes: "X/VARIOUS", "X & Various Artists"
    _ph = r'(?:various(?:\s+artists?)?|va|unknown(?:\s+artist)?)'
    name = re.sub(r'\s*[/&,;]\s*' + _ph + r'\s*$', '', name, flags=re.IGNORECASE)
    name = re.sub(r'^\s*' + _ph + r'\s*[/&,;]\s*', '', name, flags=re.IGNORECASE)
    # Strip trailing separators: & ; , /
    name = re.sub(r'[\s&;,/]+$', '', name)
    # Strip trailing incomplete patterns: "feat." "feat" "ft." at end
    name = re.sub(r'\s+(?:feat\.?|ft\.?|pres\.?)\s*$', '', name, flags=re.IGNORECASE)
    return name.strip()


# The words a credit joins two names by and a name of one act may hold as well
# ("Boy Meets Girl", "Art vs Science"): (pattern, label), in the order
# canon.split cuts at them, and only where MusicBrainz registers no name the
# word stands inside (names_around; "feat." is no such word: always cut).
JOINING_WORDS = ((r"ft\.?", "ft."), (r"vs\.?", "vs."), (r"pres\.?", "pres."), ("aka", "aka"), ("meets", "meets"))
_JOINING = "|".join(w for w, _label in JOINING_WORDS)
_JOINING_WORD = re.compile(rf"\s+(?:{_JOINING})(?=\s)", re.IGNORECASE)
_JOINS = re.compile(rf"\s+(?:{_JOINING}|&|and|with)(?=\s)", re.IGNORECASE)
# What no name reaches across: "feat.", and in a name shorter than the whole
# a list's own separators
_FEATURING = re.compile(r"\s+feat(?:uring|\.)?(?:\s+|$)", re.IGNORECASE)
_LISTED = re.compile(r"[,;]|\s/\s")
# How many joins a run of a tag's pieces is looked up with, the whole aside: no
# name MusicBrainz registers with a joining word holds more (2 of its 1,231
# hold three, 2026-12), and a DJ mix's tag names dozens
_JOINS_IN_A_NAME = 3
# A list's parts, its joining words left inside them
_PARTS = re.compile(rf"{_LISTED.pattern}|\s(?:&|and|with)(?=\s)", re.IGNORECASE)
# An abbreviation's full stop, which a tag and MusicBrainz put or leave out
_FULL_STOP = re.compile(r"(?<=\s)(ft|vs|pres)\.?(?=\s)", re.IGNORECASE)


def names_around(name: str) -> list:
    """Each joining word (JOINING_WORDS) of `name` with the names it may stand
    inside: [(where it starts, [name])] — the whole, and every run of the
    pieces around it up to _JOINS_IN_A_NAME joins. "Boy Meets Girl & Ann" is asked as itself and as "Boy
    Meets Girl". The canon looks them up before it cuts there (canon.split),
    and a node without the dump asks the other nodes for them
    (pending_slice_names): one rule, or a name the canon needs is never here.
    None longer than the slice server answers for."""
    out = []
    for word in _JOINING_WORD.finditer(name):
        at = word.start()
        lo = max((m.end() for m in _FEATURING.finditer(name) if m.end() <= at), default=0)
        hi = min((m.start() for m in _FEATURING.finditer(name) if m.start() >= word.end()), default=len(name))
        spans = [(lo, hi)]
        lo = max((m.end() for m in _LISTED.finditer(name, lo, at)), default=lo)
        hi = min((m.start() for m in _LISTED.finditer(name, word.end(), hi)), default=hi)
        joins = [m.span() for m in _JOINS.finditer(name, max(lo, at - NAME_MAX_CHARS),
                                                   min(hi, word.end() + NAME_MAX_CHARS))]
        starts = [e for _s, e in reversed(joins) if e <= at] + [lo]
        ends = [s for s, _e in joins if s >= word.end()] + [hi]
        spans += [(a, b) for i, a in enumerate(starts) for j, b in enumerate(ends) if 1 + i + j <= _JOINS_IN_A_NAME]
        out.append((at, list(dict.fromkeys(" ".join(name[a:b].split()).strip(" &;,/")
                                           for a, b in spans if b - a <= NAME_MAX_CHARS))))
    return out


def joiner_spellings(name: str) -> list:
    """`name` (whitespace collapsed) plus its joining word spelt the other
    ways that name the SAME entity: ' & ' <-> ' and ' <-> ' + '. MB registers
    many bands under 'and' ('Jon and Vangelis', 'Gerry and the Pacemakers')
    and some under '+' ('Florence + the Machine', 'Mike + The Mechanics'),
    while libraries and Last.fm tag them with '&' or 'and' ("+" since
    2026-12-20, CANON-WITH-1). And 'vs.' <-> 'vs', 'ft.' <-> 'ft', 'pres.' <->
    'pres': MB writes a name of one act either way ('MC 900 Ft Jesus', '10 Ft.
    Ganja Plant'; since 2026-12-24, CANON-MEND-2). The one copy: the slice
    server probes these (name_spellings) and the requester's canon reads by
    them (canon.match)."""
    n = " ".join(name.split())
    out = [n]
    for v in (re.sub(r"\s+&\s+", " and ", n),
              re.sub(r"\s+and\s+", " & ", n, flags=re.IGNORECASE),
              re.sub(r"\s+(?:&|and)\s+", " + ", n, flags=re.IGNORECASE),
              re.sub(r"\s+\+\s+", " and ", n),
              re.sub(r"\s+\+\s+", " & ", n)):
        if v not in out:
            out.append(v)
    return list(dict.fromkeys(out + [_FULL_STOP.sub(stop, v) for v in out for stop in (r"\1.", r"\1")]))


def name_spellings(name: str) -> list:
    """The joiner spellings of `name` and of `name` in MB's punctuation:
    every spelling the requester's reading probes (canon.occurrence), each
    exact-probed here on the same indexes, for a spelling the server never
    matched would be a permanent hole in the slice."""
    return list(dict.fromkeys(v for n in (name, mb_spelling(name))
                              for v in joiner_spellings(n)))


def _match_artist_ids(cur, name: str) -> list:
    """All mb_artist ids whose name/alias equals `name` or a deterministic
    spelling variant of it — lower-exact and f_unaccent-exact, every probe on
    an existing index. No trigram."""
    cur.execute("""
        WITH vars AS (
            SELECT lower(x) AS l, f_unaccent(x) AS f
            FROM unnest(%(vs)s::text[]) x
        )
        SELECT a.id FROM mb_artist a JOIN vars v ON lower(a.name) = v.l
        UNION
        SELECT al.artist FROM mb_artist_alias al JOIN vars v ON lower(al.name) = v.l
        UNION
        SELECT a.id FROM mb_artist a JOIN vars v ON f_unaccent(a.name) = v.f
        UNION
        SELECT al.artist FROM mb_artist_alias al JOIN vars v ON f_unaccent(al.name) = v.f
    """, {"vs": name_spellings(name)})
    return [r[0] for r in cur.fetchall()]


SEARCH_LIMIT_MAX = 10

# What one search may read. A name typed in part begins a hundred thousand
# others ("the"), and an artist's row is a block of the disk: so many names and
# as many aliases are read, those nearest to what was typed in the index's
# order, and out of them SEARCH_WEIGHED that are the name and as many that
# begin with it are weighed for the answer. Measured 2026-12-26 on the whole
# dump: 2 to 40 ms and a few thousand blocks for any beginning, with the
# listening statistics; to 70 ms without them. Reading every name instead finds
# the artist meant one to three times more in a hundred from three letters on.
SEARCH_READ = 2000
SEARCH_WEIGHED = 50
# An orchestra stands in thousands of credits; its first ones tell it from a
# stranger as well as all of them do.
SEARCH_CREDITS = 32

# One character that is a word by itself: Han, kana, a Hangul syllable.
_WORD_CHAR = re.compile("[\u3005-\u3007\u3040-\u30ff\u31f0-\u31ff\u3400-\u4dbf\u4e00-\u9fff"
                        "\uac00-\ud7a3\uf900-\ufaff\uff66-\uff9d\U00020000-\U000323af]")


def searchable(q: str) -> bool:
    """A question a dump node searches its catalogue by: two characters or
    more, or one that is a word by itself. Nodes up to 0.3.22 refuse any one
    character (HTTP 400, the Docker node 422)."""
    q = q.strip()
    return len(q) <= NAME_MAX_CHARS and (len(q) >= 2 or _WORD_CHAR.match(q) is not None)


def search_artists(conn, q: str, limit: int = SEARCH_LIMIT_MAX) -> list:
    """P2P search serve path: artist candidates for one interactive query,
    the likeliest first.

    Indexed arms only — the slice matcher's lower/f_unaccent EXACT probes
    (incl. aliases, via the same deterministic variants) plus the names and
    aliases that begin with `q`, SEARCH_READ of each. No similarity scan: the
    volunteer-cost rule of the slice path applies to search too, so remote
    search trades typo tolerance for a guaranteed-cheap probe.

    Likelier is who has more listeners, where this node holds the
    ListenBrainz statistics; the few rows a node without them got as slices
    are its owner's own artists, and an order by those would tell of him. An
    artist with no listeners known goes by his record groups. The name itself
    comes before the names that begin with it, but takes half of the answer at
    most while others wait: there are 254 called Indigo. MusicBrainz's
    special-purpose artists are nobody to look for, and to count Various
    Artists' records reads 45,000 blocks. Disambiguation is the requester's UI
    job (comment and rg_count travel along, same fields the local scope
    renders)."""
    from desktop.p2p.lb_slice_queries import DB_VERSION_KEY as LISTENS_HELD
    q = (q or "").strip()
    if not searchable(q):
        return []
    limit = max(1, min(int(limit), SEARCH_LIMIT_MAX))
    with conn.cursor() as cur:
        cur.execute("""
            WITH vars AS (
                SELECT lower(x) AS l, f_unaccent(x) AS f
                FROM unnest(%(vs)s::text[]) x
            ),
            exact_ids AS (
                SELECT a.id FROM mb_artist a JOIN vars v ON lower(a.name) = v.l
                UNION
                SELECT al.artist FROM mb_artist_alias al JOIN vars v ON lower(al.name) = v.l
                UNION
                SELECT a.id FROM mb_artist a JOIN vars v ON f_unaccent(a.name) = v.f
                UNION
                SELECT al.artist FROM mb_artist_alias al JOIN vars v ON f_unaccent(al.name) = v.f
            ),
            named AS (
                SELECT id, gid, bool_or(exact) AS exact FROM (
                    SELECT a.id, a.gid, true AS exact FROM exact_ids e JOIN mb_artist a ON a.id = e.id
                    UNION ALL
                    (SELECT a.id, a.gid, false FROM mb_artist a
                      WHERE lower(a.name) ^@ lower(%(q)s)
                      ORDER BY lower(a.name) USING ~<~ LIMIT %(read)s)
                    UNION ALL
                    SELECT a.id, a.gid, false
                      FROM (SELECT al.artist FROM mb_artist_alias al
                             WHERE lower(al.name) ^@ lower(%(q)s)
                             ORDER BY lower(al.name) USING ~<~ LIMIT %(read)s) p
                      JOIN mb_artist a ON a.id = p.artist
                ) n GROUP BY id, gid
            ),
            held AS (
                SELECT EXISTS (SELECT 1 FROM user_settings WHERE key = %(listens)s) AS listens
            ),
            known AS (
                SELECT id, exact,
                       CASE WHEN (SELECT listens FROM held) THEN
                           (SELECT l.user_count FROM lb_artist l WHERE l.artist_mbid = n.gid)
                       END AS listeners,
                       CASE WHEN NOT (SELECT listens FROM held) THEN
                           (SELECT COUNT(*) FROM mb_artist_credit_name acn WHERE acn.artist = n.id)
                       END AS credits
                FROM named n
            ),
            likeliest AS (
                SELECT * FROM (
                    SELECT id, exact, listeners,
                           ROW_NUMBER() OVER (PARTITION BY exact
                                              ORDER BY listeners DESC NULLS LAST, credits DESC, id) AS place
                    FROM known) k
                WHERE place <= %(weighed)s
            ),
            placed AS (
                SELECT id, exact,
                       ROW_NUMBER() OVER (PARTITION BY exact
                                          ORDER BY listeners DESC NULLS LAST, records DESC, id) AS place
                FROM (SELECT k.id, k.exact, k.listeners,
                             CASE WHEN k.listeners IS NULL THEN
                                 (SELECT COUNT(*) FROM mb_release_group rg WHERE rg.artist_credit IN (
                                     SELECT acn.artist_credit FROM mb_artist_credit_name acn
                                     WHERE acn.artist = k.id LIMIT %(credits)s))
                             END AS records
                      FROM likeliest k JOIN mb_artist a ON a.id = k.id
                      WHERE a.type IS DISTINCT FROM 3 OR lower(a.name) !~ %(special)s) w
            ),
            answer AS (
                SELECT id, exact, place FROM placed
                ORDER BY (exact AND place <= %(namesakes)s) DESC, exact, place
                LIMIT %(limit)s
            )
            SELECT a.gid::text, a.name, a.comment,
                   (SELECT COUNT(*) FROM mb_release_group rg WHERE rg.artist_credit IN (
                       SELECT acn.artist_credit FROM mb_artist_credit_name acn
                       WHERE acn.artist = a.id)) AS rg_count
            FROM answer w JOIN mb_artist a ON a.id = w.id
            ORDER BY w.exact DESC, w.place
        """, {"vs": name_spellings(q), "q": q, "read": SEARCH_READ, "weighed": SEARCH_WEIGHED,
              "credits": SEARCH_CREDITS, "listens": LISTENS_HELD, "special": _SPECIAL_PURPOSE.pattern,
              "namesakes": (limit + 1) // 2, "limit": limit})
        return [{"gid": r[0], "name": r[1], "comment": r[2],
                 "rg_count": int(r[3] or 0)} for r in cur.fetchall()]


def _fetch(cur, table: str, where_sql: str, params, truncated: list):
    """Rows of `table` (SLICE_TABLES column order) matching `where_sql`.
    Applies the per-table row cap and records overflow in `truncated`."""
    cols = ", ".join(SLICE_TABLES[table])
    limit = TABLE_ROW_LIMITS.get(table)
    sql = f"SELECT {cols} FROM {table} WHERE {where_sql}"
    if limit:
        sql += f" LIMIT {limit + 1}"
    cur.execute(sql, params)
    rows = cur.fetchall()
    if limit and len(rows) > limit:
        truncated.append(table)
        rows = rows[:limit]
    return [[_ser(v) for v in row] for row in rows]


def match_artist_ids(conn, name: str) -> list:
    """The mb_artist ids the slice of `name` covers, sorted. Raises DumpBusy
    while the loader runs."""
    with conn.cursor() as cur:
        # The loader holds this lock exclusive for its whole pass over the tables —
        # serving half-loaded tables would poison the requester, so answer
        # 503. A shared probe: a canon run reading mb_* is no reason to refuse.
        cur.execute("SELECT pg_try_advisory_lock_shared(%s)", (MB_LOAD_LOCK_KEY,))
        if not cur.fetchone()[0]:
            raise DumpBusy()
        cur.execute("SELECT pg_advisory_unlock_shared(%s)", (MB_LOAD_LOCK_KEY,))
        return sorted(set(_match_artist_ids(cur, name.strip())))


def _voice_subtree(cur, tables: dict, a_ids: list, truncated: list) -> None:
    """The voice facts of the matched Groups and Choirs (mb_artist_voice):
    who MusicBrainz names a member of each, its own singers' vocal credits
    on the recordings already in `tables` that its credits name (a guest's
    are never read, so never carried), the links and attributes those
    relations name, and the members' bare mb_artist rows for their type and
    gender."""
    cur.execute("SELECT id FROM mb_artist WHERE id = ANY(%s) AND type IN (2, 6)", (a_ids,))
    groups = sorted(r[0] for r in cur.fetchall())
    tables["mb_l_artist_artist"] = _fetch(
        cur, "mb_l_artist_artist", "entity1 = ANY(%s)", (groups,), truncated)
    aa = SLICE_TABLES["mb_l_artist_artist"]
    members = {row[aa.index("entity0")] for row in tables["mb_l_artist_artist"]}

    acn = SLICE_TABLES["mb_artist_credit_name"]
    credits = {row[acn.index("artist_credit")] for row in tables["mb_artist_credit_name"]
               if row[acn.index("artist")] in groups}
    rec = SLICE_TABLES["mb_recording"]
    rec_ids = sorted(row[rec.index("id")] for row in tables["mb_recording"]
                     if row[rec.index("artist_credit")] in credits)
    tables["mb_l_artist_recording"] = _fetch(
        cur, "mb_l_artist_recording", "entity1 = ANY(%s) AND entity0 = ANY(%s)",
        (rec_ids, sorted(members | set(groups))), truncated)

    ar = SLICE_TABLES["mb_l_artist_recording"]
    link_ids = sorted({row[aa.index("link")] for row in tables["mb_l_artist_artist"]}
                      | {row[ar.index("link")] for row in tables["mb_l_artist_recording"]})
    tables["mb_link"] = _fetch(cur, "mb_link", "id = ANY(%s)", (link_ids,), truncated)
    tables["mb_link_attribute"] = _fetch(
        cur, "mb_link_attribute", "link = ANY(%s)", (link_ids,), truncated)

    held = {row[SLICE_TABLES["mb_artist"].index("id")] for row in tables["mb_artist"]}
    if members - held:
        tables["mb_artist"] += _fetch(
            cur, "mb_artist", "id = ANY(%s)", (sorted(members - held),), truncated)


def get_slice_one(conn, name: str, artist_ids: Optional[list] = None) -> dict:
    """ONE artist's slice subtree — the v2 signing unit. Batch requests are
    served as a loop of these on the server (with the blob cache in
    between), never as a merged payload: a merged payload cannot carry
    per-name signatures. `artist_ids`: the match already made."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name must be a non-empty string")

    all_ids = set(match_artist_ids(conn, name) if artist_ids is None else artist_ids)
    with conn.cursor() as cur:
        matched = {name: sorted(all_ids)}

        version = dump_version_file()
        if not all_ids:
            return {"dump_version": version, "artists_matched": matched,
                    "columns": {}, "tables": {}, "truncated": []}

        truncated: list = []
        tables: dict = {}
        a_ids = sorted(all_ids)

        tables["mb_artist"] = _fetch(cur, "mb_artist", "id = ANY(%s)", (a_ids,), truncated)
        tables["mb_artist_alias"] = _fetch(
            cur, "mb_artist_alias", "artist = ANY(%s)", (a_ids,), truncated)

        cur.execute("SELECT DISTINCT artist_credit FROM mb_artist_credit_name"
                    " WHERE artist = ANY(%s)", (a_ids,))
        ac_ids = sorted(r[0] for r in cur.fetchall())

        tables["mb_artist_credit"] = _fetch(
            cur, "mb_artist_credit", "id = ANY(%s)", (ac_ids,), truncated)
        # ALL members of every touched credit, not just the queried artists —
        # multi-artist credits must arrive whole for credit→artist joins.
        tables["mb_artist_credit_name"] = _fetch(
            cur, "mb_artist_credit_name", "artist_credit = ANY(%s)", (ac_ids,), truncated)

        # Bare mb_artist rows for co-credited collaborators (no subtree): cheap
        # PK lookups that keep acn.artist joins and the artist_mbids meta
        # trigger working. Their own slices are still requested normally — the
        # provenance log only records the names actually queried.
        acn_artist_col = SLICE_TABLES["mb_artist_credit_name"].index("artist")
        collab_ids = sorted({row[acn_artist_col]
                             for row in tables["mb_artist_credit_name"]} - all_ids)
        if collab_ids:
            tables["mb_artist"] += _fetch(
                cur, "mb_artist", "id = ANY(%s)", (collab_ids,), truncated)

        tables["mb_release_group"] = _fetch(
            cur, "mb_release_group", "artist_credit = ANY(%s)", (ac_ids,), truncated)
        rg_id_col = SLICE_TABLES["mb_release_group"].index("id")
        rg_ids = sorted(row[rg_id_col] for row in tables["mb_release_group"])

        tables["mb_release_group_secondary_type_join"] = _fetch(
            cur, "mb_release_group_secondary_type_join",
            "release_group = ANY(%s)", (rg_ids,), truncated)

        tables["mb_release"] = _fetch(
            cur, "mb_release", "release_group = ANY(%s)", (rg_ids,), truncated)
        r_id_col = SLICE_TABLES["mb_release"].index("id")
        r_ids = sorted(row[r_id_col] for row in tables["mb_release"])

        tables["mb_release_country"] = _fetch(
            cur, "mb_release_country", "release = ANY(%s)", (r_ids,), truncated)
        tables["mb_release_unknown_country"] = _fetch(
            cur, "mb_release_unknown_country", "release = ANY(%s)", (r_ids,), truncated)

        tables["mb_medium"] = _fetch(
            cur, "mb_medium", "release = ANY(%s)", (r_ids,), truncated)
        m_id_col = SLICE_TABLES["mb_medium"].index("id")
        m_ids = sorted(row[m_id_col] for row in tables["mb_medium"])

        tables["mb_track"] = _fetch(
            cur, "mb_track", "medium = ANY(%s)", (m_ids,), truncated)
        rec_col = SLICE_TABLES["mb_track"].index("recording")
        rec_ids = sorted({row[rec_col] for row in tables["mb_track"]
                          if row[rec_col] is not None})

        # Track-referenced recordings PLUS standalone recordings credited to
        # the matched artists — the content-resolve candidate pool matches
        # recordings by artist credit, not only via release tracklists.
        recordings = _fetch(cur, "mb_recording", "id = ANY(%s)", (rec_ids,), truncated)
        rec_id_col = SLICE_TABLES["mb_recording"].index("id")
        seen_rec = {row[rec_id_col] for row in recordings}
        for row in _fetch(cur, "mb_recording", "artist_credit = ANY(%s)",
                          (ac_ids,), truncated):
            if row[rec_id_col] not in seen_rec:
                seen_rec.add(row[rec_id_col])
                recordings.append(row)
        tables["mb_recording"] = recordings

        _voice_subtree(cur, tables, a_ids, truncated)

        # Bandcamp pages (the one store): release links for the whole
        # subtree, artist links for the matched artists — a collaborator's own
        # page rides in that artist's slice. A dump loaded under a wider filter
        # (0.3.17, 0.3.18) holds other pages too until its next load: they stay
        # out of the blob, which says what v4 signed.
        shop = "entity1 IN (SELECT u.id FROM mb_url u WHERE u.url ~* %s)"
        tables["mb_l_release_url"] = _fetch(
            cur, "mb_l_release_url", f"entity0 = ANY(%s) AND {shop}", (r_ids, BANDCAMP_PAGE), truncated)
        tables["mb_l_artist_url"] = _fetch(
            cur, "mb_l_artist_url", f"entity0 = ANY(%s) AND {shop}", (a_ids, BANDCAMP_PAGE), truncated)
        url_ids = sorted(
            {row[SLICE_TABLES["mb_l_release_url"].index("entity1")]
             for row in tables["mb_l_release_url"]} |
            {row[SLICE_TABLES["mb_l_artist_url"].index("entity1")]
             for row in tables["mb_l_artist_url"]})
        tables["mb_url"] = _fetch(cur, "mb_url", "id = ANY(%s)", (url_ids,), truncated)

        tables["mb_artist_tag"] = _fetch(
            cur, "mb_artist_tag", "artist = ANY(%s) AND count > 0", (a_ids,), truncated)
        tables["mb_release_group_tag"] = _fetch(
            cur, "mb_release_group_tag", "release_group = ANY(%s)", (rg_ids,), truncated)
        tag_ids = sorted(
            {row[SLICE_TABLES["mb_artist_tag"].index("tag")]
             for row in tables["mb_artist_tag"]} |
            {row[SLICE_TABLES["mb_release_group_tag"].index("tag")]
             for row in tables["mb_release_group_tag"]})
        tables["mb_tag"] = _fetch(cur, "mb_tag", "id = ANY(%s)", (tag_ids,), truncated)

        area_col = SLICE_TABLES["mb_artist"].index("area")
        area_ids = sorted({row[area_col] for row in tables["mb_artist"]
                           if row[area_col] is not None})
        tables["mb_area"] = _fetch(cur, "mb_area", "id = ANY(%s)", (area_ids,), truncated)

        for t in _DICT_TABLES:
            tables[t] = _fetch(cur, t, "TRUE", None, truncated)

    return {
        "dump_version": version,
        "artists_matched": matched,
        "columns": {t: SLICE_TABLES[t] for t in tables},
        "tables": tables,
        "truncated": truncated,
    }


# ---------------------------------------------------------------------------
# Requester side — which names still need a slice
# ---------------------------------------------------------------------------

# A name the pool asks — what a dump node serves (servable_name): asked
# otherwise, a name would come back `missing` every cycle. One predicate for
# the pool and for what waits on it (unanswered_artists). %(name_max)s is
# NAME_MAX_CHARS.
_ASKABLE = """{name} IS NOT NULL AND btrim({name}) <> ''
                  AND length(btrim({name})) <= %(name_max)s
                  AND {name} !~ '[[:cntrl:]]'
                  AND lower(btrim({name})) !~ '^\\[.*\\]$'
                  AND lower(btrim({name})) <> 'various artists'"""


def joined_tags(cur) -> list:
    """The tag artists of this node's files, here or at the HQPlayer, that
    hold a joining word (JOINING_WORDS) — by the canon's own pattern: what
    PostgreSQL calls a space depends on the database's locale."""
    cur.execute("""
        SELECT DISTINCT coalesce(nullif(f.raw_artist, ''), f.raw_album_artist)
          FROM (SELECT raw_artist, raw_album_artist FROM media_files
                UNION ALL
                SELECT raw_artist, raw_album_artist FROM hqp_library_files) f
         WHERE coalesce(nullif(f.raw_artist, ''), f.raw_album_artist) ~* %s""",
                ("|".join(label.rstrip(".") for _word, label in JOINING_WORDS),))
    return [tag for tag, in cur.fetchall() if _JOINING_WORD.search(tag)]


def names_read(tag: str) -> set:
    """The names the canon looks up to read a tag artist that holds a joining
    word: those the word may stand inside, and the parts of the list it is in
    and their runs ("Ann" of "Boy Meets Girl & Ann": a compound is cut only
    where every part is an artist), none where "feat." cuts first."""
    name = clean_artist_name(tag) or tag
    names = {n for _at, around in names_around(name) for n in around}
    if not _FEATURING.search(name):
        edges = [0] + [x for m in _PARTS.finditer(name) for x in m.span()] + [len(name)]
        parts = [(a, b) for a, b in zip(edges[::2], edges[1::2]) if name[a:b].strip()]
        names |= {name[a:b].strip() for i, (a, _b) in enumerate(parts)
                  for _a, b in parts[i:i + 1 + _JOINS_IN_A_NAME]}
    return names


def pending_slice_names(conn, limit: int = 200) -> list:
    """The artist names the local canon pipeline waits on — up to `limit` of
    them, DRAWN AT RANDOM from all of them, each in one form (lower(btrim()),
    the slice key the matcher folds case to anyway). What a packet carries
    must not tell why this node asks (the mixed stream, 2026-11-14): the
    owner's files and the names imported scrobbles wait on, the similar
    artists Sautium discovers and the names canon re-asks are one pool, and
    a request mixes them in random order, with no ranking and no casing to
    tell them apart. A receiver learns that this node asks about a name,
    never which of its reasons it is.

    The pool, minus the names a peer already answered (mb_slice_fetches — a
    zero-match included, the slice is a closed world per name; an answered name
    whose answer an event has outrun is outdated_names'):
    - owned artists past their last_mb_sync watermark — here or at the
      HQPlayer (canonicalize_pending's feed): album canon, editions,
      discographies and carry pushability gate on them;
    - the names a tag artist of an owned file that holds a joining word is
      read by ("Boy Meets Girl": names_read): the file is on the credit's
      first name until a slice brings one the word stands inside, and is read
      again then (canon.split; mb_slice_client wakes the artist it is on);
    - the names imported Last.fm scrobbles wait on (pending_scrobble_artists)
      — canon.scrobbles places them once their slice is here — but not
      while an import's walk is reading pages: the walk reads the newest
      scrobbles first, and names drawn mid-walk would be the most recent
      listens'. They join once the walk stops, at the stream's own pace;
    - canonized artists never shelved (artist_mbids row, no files,
      last_album_sync NULL): the seed picks and carried phantoms a fresh
      replica arrives with, and the scrobble canon's artists asked again
      under MusicBrainz's spelling — the discography sync answers no_source
      for them until their slice lands (discography._mb_source_covers);
    - phantom stubs without an artist_mbids row (phantom canon's feed);
    - the names the AI canon proposed whose slice is not here
      (ai_slice_asks): one artist of a name is one in MusicBrainz only in
      the name's own slice, and the proposing name waits for it;
    - canonized artists the ledger no longer vouches for: an artist_mbids
      row and no mb_slice_fetches row (016 reset the ledger when the wire
      format grew; canon a peer sealed rather than a slice of the name's
      own). discography._mb_source_covers and the Buy resolver read a fetch
      row as "the local facts for this name are complete and current", and
      without one they answer no_source / unknown for good; re-asking
      restores that invariant (measured on the macOS node after 016: 299
      of 547 canonized names, 6 695 of 7 280 phantom albums stuck on
      unknown).
    MB's special-purpose artists ([unknown], [traditional], Various
    Artists…) are left out: their subtree is every record on Earth, capped
    and useless. Until 2026-11-14 the pool was asked tier by tier — the
    owned first, the waiting room by scrobble count (the only tier sent
    lowercased), the stubs near a recent listen before the rest — which put
    the reason for each name on the wire."""
    with conn.cursor() as cur:
        read = sorted(set().union(*map(names_read, joined_tags(cur))))
        cur.execute("""
            WITH pending AS (
                SELECT unnest(%(read)s::text[]) AS name
                UNION ALL
                SELECT ar.name
                FROM artists ar
                WHERE EXISTS (
                    SELECT 1 FROM track_artists ta
                    JOIN owned_files mf ON mf.track_id = ta.track_id
                    WHERE ta.artist_id = ar.id AND ta.role = 'primary'
                      AND (ar.last_mb_sync IS NULL OR mf.content_at > ar.last_mb_sync))
                UNION ALL
                SELECT n.name_key
                FROM pending_scrobble_artists n
                WHERE n.artist_id IS NULL
                  AND EXISTS (SELECT 1 FROM pending_scrobbles ps WHERE ps.name_key = n.name_key)
                  AND NOT EXISTS (SELECT 1 FROM lastfm_import li WHERE li.reading_since IS NOT NULL)
                  AND NOT EXISTS (SELECT 1 FROM listenbrainz_import li WHERE li.reading_since IS NOT NULL)
                UNION ALL
                SELECT a.name
                FROM artists a
                WHERE a.last_album_sync IS NULL
                  AND EXISTS (SELECT 1 FROM artist_mbids am WHERE am.artist_id = a.id)
                  AND NOT EXISTS (SELECT 1 FROM track_artists ta
                                  JOIN owned_files mf ON mf.track_id = ta.track_id
                                  WHERE ta.artist_id = a.id)
                UNION ALL
                SELECT a.name
                FROM artists a
                WHERE EXISTS (SELECT 1 FROM similar_artists sa
                              WHERE sa.similar_artist_id = a.id)
                  AND NOT EXISTS (SELECT 1 FROM track_artists ta
                                  WHERE ta.artist_id = a.id)
                  AND NOT EXISTS (SELECT 1 FROM artist_mbids am
                                  WHERE am.artist_id = a.id)
                UNION ALL
                SELECT a.name
                FROM artists a
                WHERE EXISTS (SELECT 1 FROM artist_mbids am
                              WHERE am.artist_id = a.id)
                UNION ALL
                SELECT s.name_key FROM ai_slice_asks s
            ),
            keyed AS (
                SELECT DISTINCT lower(btrim(p.name)) AS key
                FROM pending p
                WHERE """ + _ASKABLE.format(name="p.name") + """
            )
            SELECT k.key FROM keyed k
            -- a signed zero-match closes a name for 30 days, then it is asked
            -- again — of another author's source where one answers; a void
            -- answer (its blob lost a clash, a rebuild left it out) closes
            -- nothing
            WHERE NOT EXISTS (SELECT 1 FROM mb_slice_fetches f
                              WHERE f.name_key = k.key AND NOT f.void
                                AND (f.matched_ids > 0 OR f.fetched_at > now() - interval '30 days'))
            ORDER BY random()
            LIMIT %(lim)s
        """, {"lim": limit, "name_max": NAME_MAX_CHARS, "read": read})
        names = [r[0] for r in cur.fetchall()]
        # The ledger is keyed by name_key, which SQL's lower(btrim()) matches
        # for every name but a few (a non-breaking space, a dotted capital I):
        # those are told by the key itself, or they would be asked every cycle.
        keys = {n: name_key(n) for n in names}
        cur.execute("""SELECT name_key FROM mb_slice_fetches
                        WHERE name_key = ANY(%s) AND NOT void
                          AND (matched_ids > 0 OR fetched_at > now() - interval '30 days')""",
                    (sorted(set(keys.values())),))
        closed = {r[0] for r in cur.fetchall()}
        return [n for n in names if keys[n] not in closed]


# The version of the first dump a day after {t} (UTC): what a dump holds is
# judged by the day it was cut on.
_DAY_AFTER = "to_char({t} + 1, 'YYYYMMDD') || '-000000'"
_UTC_DAY = "({t} AT TIME ZONE 'UTC')::date"
# The groups MusicBrainz's list of the artist {a} names, of {kinds}, that no
# tracklist here holds: the list as this node read it, a merged MBID's under
# the artist it leads to. A group's row alone is no album — an answer may name
# one and leave out what is on it. The kinds are told first (OFFSET 0 keeps the
# planner from turning it round): the look for tracks is the dear part.
_LISTED_UNHELD = """
      FROM (SELECT l.release_group, l.browsed_at
              FROM artist_mbids am
              JOIN mbws_answers la ON la.kind = 'artist_release_groups' AND la.mbid = am.mbid
              JOIN mbws_artist_release_groups l ON l.artist = la.target
              JOIN mbws_release_groups g ON g.mbid = l.release_group
             WHERE am.artist_id = {a} AND {kinds}
            OFFSET 0) l
     WHERE NOT EXISTS (SELECT 1 FROM mb_release_group r
                         JOIN mb_release rl ON rl.release_group = r.id
                         JOIN mb_medium m ON m.release = rl.id
                         JOIN mb_track t ON t.medium = m.id
                        WHERE r.gid = l.release_group)"""
_SHELVED = """(g.primary_type = ANY(%(shelf)s)
             AND NOT EXISTS (SELECT 1 FROM mbws_release_group_types gt
                              WHERE gt.release_group = g.mbid AND gt.secondary_type = ANY(%(unshelved)s)))"""


def outdated_names(conn, newest: Optional[str], limit: int = 200) -> dict:
    """{name: the version its answer must be of, or later} for up to `limit`
    names, at random, whose matching answer an event of this node's own has
    outrun — and that a dump of `newest`, the latest a reachable source serves,
    answers better. A name is closed for the dump it was answered from, not for
    good; what opens it, for an artist with an owned file or a listen completed
    here (an imported history's alone asks for nothing with a dump's name on
    it — a request that carries one says that something happened here):

    - MusicBrainz's own list of his groups (mb_answers, read again when a
      month old) names one no tracklist here holds — of a kind the shelf shows,
      or of any where he has a copy whose album has no group;
    - such a copy came, and no list of his was read since: MusicBrainz may
      know its album by now;
    - the same copy a month after his last answer, where he has no MBID, so
      no list to read.

    Each asks for a dump cut after the day of its event, and an answer from
    one closes the name until the next event: a name is asked once a list,
    whatever number of dumps comes between. Everyone else's names stay closed:
    opened at every dump, the tens of thousands of artists a node knows would
    be asked for all day, twice a week. Nothing is stored — the events are the
    rows themselves. (An artist whose name_key SQL's lower(btrim()) does not
    make — a dotted capital I — is not found here and stays closed.)"""
    if newest is None or limit <= 0:
        return {}
    with conn.cursor() as cur:
        cur.execute(f"""
            WITH engaged AS (
                SELECT ta.artist_id FROM track_artists ta JOIN owned_files f ON f.track_id = ta.track_id
                UNION
                SELECT ta.artist_id FROM track_artists ta
                  JOIN listening_history lh ON lh.track_id = ta.track_id
                 WHERE lh.completed AND NOT lh.skipped AND lh.source = 'sautium'),
            held AS MATERIALIZED (
                SELECT a.id, f.name_key, f.dump_version, f.fetched_at
                  FROM engaged e JOIN artists a ON a.id = e.artist_id
                  JOIN mb_slice_fetches f ON f.name_key = lower(btrim(a.name))
                 WHERE NOT f.void AND f.matched_ids > 0 AND f.dump_version < %(newest)s),
            ungrouped AS MATERIALIZED (
                SELECT h.id, max(f.content_at) AS came
                  FROM held h JOIN track_artists ta ON ta.artist_id = h.id AND ta.role = 'primary'
                  JOIN owned_files f ON f.track_id = ta.track_id
                  JOIN album_variants av ON av.id = f.album_variant_id
                  JOIN albums al ON al.id = av.album_id AND al.musicbrainz_id IS NULL AND NOT al.loose
                 GROUP BY h.id),
            needed AS (
                SELECT h.name_key, h.dump_version, u.need
                  FROM held h CROSS JOIN LATERAL (
                       SELECT max({_DAY_AFTER.format(t=_UTC_DAY.format(t="l.browsed_at"))}) AS need
                       {_LISTED_UNHELD.format(a="h.id", kinds=f"({_SHELVED} OR EXISTS "
                                              "(SELECT 1 FROM ungrouped c WHERE c.id = h.id))")}) u
                UNION ALL
                SELECT h.name_key, h.dump_version, {_DAY_AFTER.format(t=_UTC_DAY.format(t="c.came"))}
                  FROM held h JOIN ungrouped c ON c.id = h.id
                 WHERE NOT EXISTS (SELECT 1 FROM artist_mbids am
                                     JOIN mbws_answers la ON la.kind = 'artist_release_groups' AND la.mbid = am.mbid
                                    WHERE am.artist_id = h.id AND la.answered_at > c.came)
                UNION ALL
                SELECT h.name_key, h.dump_version, left(h.dump_version, 8) || '-999999'
                  FROM held h JOIN ungrouped c ON c.id = h.id
                 WHERE h.fetched_at <= now() - interval '30 days'
                   AND NOT EXISTS (SELECT 1 FROM artist_mbids am WHERE am.artist_id = h.id))
            SELECT name_key, max(need) FROM needed
             WHERE need > dump_version AND need <= %(newest)s
             GROUP BY name_key ORDER BY random() LIMIT %(lim)s
        """, {"newest": newest, "lim": limit, "shelf": list(SHELF_PRIMARY),
              "unshelved": list(SHELF_NOT_SECONDARY)})
        return dict(cur.fetchall())


def listed_unheld(conn, nk: str, version: str) -> set:
    """The groups of the shelf's kinds that MusicBrainz's list of an artist
    named `nk` names and no tracklist here holds, though an answer of
    `version` was cut after the list was read."""
    with conn.cursor() as cur:
        cur.execute(f"""SELECT x.release_group::text
                          FROM artists a CROSS JOIN LATERAL (
                               SELECT l.release_group {_LISTED_UNHELD.format(a="a.id", kinds=_SHELVED)}
                                  AND {_DAY_AFTER.format(t=_UTC_DAY.format(t="l.browsed_at"))} <= %(v)s) x
                         WHERE lower(btrim(a.name)) = %(nk)s""",
                    {"nk": nk, "v": version, "shelf": list(SHELF_PRIMARY),
                     "unshelved": list(SHELF_NOT_SECONDARY)})
        return {r[0] for r in cur.fetchall()}


def close_outdated(conn, versions: dict) -> None:
    """These names' answers, of the dumps given, may not take the held ones'
    place: closed for those dumps like any answered name, until the next event."""
    with conn.cursor() as cur:
        cur.execute("""UPDATE mb_slice_fetches f
                          SET dump_version = GREATEST(f.dump_version, v.version), fetched_at = now()
                         FROM unnest(%s::text[], %s::text[]) AS v(name_key, version)
                        WHERE f.name_key = v.name_key AND NOT f.void""",
                    (list(versions), list(versions.values())))
    conn.commit()


def unanswered_artists(conn, artist_ids) -> set:
    """Of `artist_ids`, the artists whose MusicBrainz facts are not here yet:
    on a node without the dump, those whose own name the pool asks
    (_ASKABLE) and no slice has answered — a zero-match is an answer, a
    void one none —, the ledger keyed as pending_slice_names keys it (SQL's
    lower(btrim()), then name_key). Empty on a node with the dump. The canon
    decides none of them on rows that name no candidate for them, and the
    one-time wake (db_migrate's mb_facts_wake_v1) wakes those stamped so."""
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM user_settings WHERE key = %s", (DB_VERSION_KEY,))
        if cur.fetchone() is not None:
            return set()
        cur.execute("SELECT id::text, lower(btrim(name)) FROM artists "
                    "WHERE id = ANY(%(ids)s::uuid[]) AND " + _ASKABLE.format(name="name"),
                    {"ids": list(artist_ids), "name_max": NAME_MAX_CHARS})
        keys = {aid: name_key(key) for aid, key in cur.fetchall()}
        if not keys:
            return set()
        cur.execute("SELECT name_key FROM mb_slice_fetches WHERE name_key = ANY(%s) AND NOT void",
                    (sorted(set(keys.values())),))
        answered = {r[0] for r in cur.fetchall()}
    return {aid for aid, key in keys.items() if key not in answered}


# ---------------------------------------------------------------------------
# v2 blob cache + replication (the phase-E replacement)
# ---------------------------------------------------------------------------
# One table serves three roles at once. On a DUMP node it is the hot cache:
# a prolific artist (Bach: ~30 MB raw, ~8 s of query time) is computed and
# signed once per dump version, then served as stored bytes. On a REPLICA it
# is the re-serve inventory: verified blobs are kept verbatim with the
# ORIGINAL author's signature, so any number of hops can verify
# independently and no re-serialization contract with the database exists.
# On the wire it is the payload itself — gzip bytes, base64 in JSON.
#
# Replicas skip blobs above RESERVE_BLOB_MAX_GZ: the expensive names are
# exactly the ones every dump node already serves from cache for free, and
# replicating them would bloat every fan's DB with the same megabytes. The
# body of the distribution (tens of KB) is what spreads.

RESERVE_BLOB_MAX_GZ = 2 * 1024 * 1024

# An artist {a} (an SQL expression) the imported history placed: a waiting
# name resolved to it, or a listen imported from Last.fm or ListenBrainz.
_HISTORY_ARTIST_SQL = """(EXISTS (SELECT 1 FROM pending_scrobble_artists lo_n WHERE lo_n.artist_id = {a})
       OR EXISTS (SELECT 1 FROM track_artists lo_ta
                    JOIN listening_history lo_lh ON lo_lh.track_id = lo_ta.track_id
                   WHERE lo_ta.artist_id = {a} AND lo_lh.source <> 'sautium'))"""
# What another node may already know of an artist {a}: a file owned here or at
# the HQPlayer, or a completed listen on this node.
_KNOWN_ARTIST_SQL = """(EXISTS (SELECT 1 FROM track_artists lo_ta
                    JOIN owned_files lo_f ON lo_f.track_id = lo_ta.track_id
                   WHERE lo_ta.artist_id = {a})
       OR EXISTS (SELECT 1 FROM track_artists lo_ta
                    JOIN listening_history lo_lh ON lo_lh.track_id = lo_ta.track_id
                   WHERE lo_ta.artist_id = {a} AND lo_lh.source = 'sautium'
                     AND lo_lh.completed AND NOT lo_lh.skipped))"""

# Whether a blob this node fetched for the name keyed {nk} (an SQL expression)
# serves this node only — the origin it had when fetched (2026-11-14): a
# re-served blob answers "did you fetch X?" to anyone who asks, so what the
# owner's imported history and his own lookups brought stays here. Local: the
# name waits in the waiting room (pending_scrobble_artists), or it names an
# artist the history placed — unless the name names an artist another node may
# already know of (the caveat concedes it). A name no artist here bears — a
# spelling of the history's own, once its scrobbles were placed under
# MusicBrainz's and its waiting row went with the last of them; an owned
# artist's or a stub's spelling the canon renamed since; a lookup that minted
# nothing — is told by the artists its slice covers (slice_index, written at
# the import before this is read): local when every one bound here is the
# history's alone, or none is bound at all. A fetch for the person
# (Discovery's mint, the assistant's resolve) is local whatever the name
# (MBSliceClient's `for_person`); a pick's binding says nothing here, since the
# seed brings the master's own picks under the same confidence. The
# similar-artist stubs, the seed's picks and carried phantoms re-serve as
# before. Read at the import and by the one-time marking of the blobs kept
# before (db_migrate `slice_origins_v1`).
LOCAL_ONLY_SQL = f"""(
    (EXISTS (SELECT 1 FROM pending_scrobble_artists lo_n WHERE lo_n.name_key = {{nk}})
     OR EXISTS (SELECT 1 FROM artists lo_a
                 WHERE lower(btrim(lo_a.name)) = {{nk}} AND {_HISTORY_ARTIST_SQL.format(a="lo_a.id")})
     OR (NOT EXISTS (SELECT 1 FROM artists lo_x WHERE lower(btrim(lo_x.name)) = {{nk}})
         AND NOT EXISTS (SELECT 1 FROM slice_index lo_i
                           JOIN artist_mbids lo_m ON lo_m.mbid = ANY(lo_i.subject_artists)
                          WHERE lo_i.family = 'mb' AND lo_i.key = {{nk}}
                            AND NOT ({_HISTORY_ARTIST_SQL.format(a="lo_m.artist_id")}
                                     AND NOT {_KNOWN_ARTIST_SQL.format(a="lo_m.artist_id")}))))
    AND NOT EXISTS (SELECT 1 FROM artists lo_a
                     WHERE lower(btrim(lo_a.name)) = {{nk}} AND {_KNOWN_ARTIST_SQL.format(a="lo_a.id")}))"""


def local_only(conn, nk: str) -> bool:
    """LOCAL_ONLY_SQL for the name `nk`, as things stand now."""
    with conn.cursor() as cur:
        cur.execute("SELECT " + LOCAL_ONLY_SQL.format(nk="%(nk)s"), {"nk": nk})
        return bool(cur.fetchone()[0])


def cached_slice(conn, nk: str):
    with conn.cursor() as cur:
        cur.execute("SELECT dump_version, author_pubkey, sig, blob_gz, local_only"
                    "  FROM mb_slice_blobs WHERE name_key = %s", (nk,))
        row = cur.fetchone()
    if not row:
        return None
    return {"dump_version": row[0], "author_pubkey": row[1].strip(),
            "sig": row[2].strip(), "blob_gz": bytes(row[3]), "local_only": row[4]}


def store_slice_blob(conn, nk: str, dump_version: str, author_pubkey: str,
                     sig: str, blob_gz: bytes, cap: bool = True,
                     match: Optional[str] = None, relay: Optional[str] = None,
                     contested: bool = False, mbids=(), local: bool = False) -> bool:
    """Upsert one verified blob, with its payload's hash and the MBIDs of its
    artist, group, release and recording rows (`mbids`, which a settled clash
    finds its carriers by). `cap=True` is the replica posture: a blob too
    large to keep is not stored, and the name's older blob goes with it — the
    kept blobs always say what the ledger says; `local` keeps it for this
    node alone (LOCAL_ONLY_SQL). A dump node stores its own regardless — that
    is the cache, each blob under the `match` key of what it covers, `relay`
    None. Another blob in its place is checked anew before it passes on, and
    what waited on the one it replaces — its clashes, its check's draw — goes
    with it; the same bytes again keep their verdict and their arrival."""
    payload = hashlib.sha256(blob_gz).hexdigest()
    # A dump node's own build (cap False) is dated to the day; a replica's
    # blob keeps the moment it arrived, which its checks read.
    created = "date_trunc('day', now())" if not cap else "now()"
    with conn.cursor() as cur:
        cur.execute("""DELETE FROM slice_check_plans p
                        WHERE p.family = 'mb' AND p.key = %(k)s
                          AND NOT EXISTS (SELECT 1 FROM mb_slice_blobs b
                                           WHERE b.name_key = %(k)s AND b.payload_sha256 = %(p)s)""",
                    {"k": nk, "p": payload})
        cur.execute("DELETE FROM slice_clashes WHERE family = 'mb' AND key = %s AND payload_sha256 <> %s",
                    (nk, payload))
        if cap and len(blob_gz) > RESERVE_BLOB_MAX_GZ:
            cur.execute("DELETE FROM mb_slice_blobs WHERE name_key = %s", (nk,))
            cur.execute("DELETE FROM slice_clashes WHERE family = 'mb' AND key = %s", (nk,))
            return False
        cur.execute(f"""
            INSERT INTO mb_slice_blobs
                   (name_key, dump_version, author_pubkey, sig, blob_gz, match_key, relay,
                    contested, payload_sha256, mbids, local_only, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::uuid[], %s, {created})
            ON CONFLICT (name_key) DO UPDATE SET
                dump_version = EXCLUDED.dump_version,
                author_pubkey = EXCLUDED.author_pubkey,
                sig = EXCLUDED.sig,
                blob_gz = EXCLUDED.blob_gz,
                match_key = EXCLUDED.match_key,
                relay = EXCLUDED.relay,
                contested = EXCLUDED.contested,
                mbids = EXCLUDED.mbids,
                local_only = EXCLUDED.local_only,
                checked_at = CASE WHEN mb_slice_blobs.payload_sha256 = EXCLUDED.payload_sha256
                                  THEN mb_slice_blobs.checked_at END,
                suspect = coalesce(mb_slice_blobs.payload_sha256 = EXCLUDED.payload_sha256, FALSE)
                          AND mb_slice_blobs.suspect,
                created_at = CASE WHEN mb_slice_blobs.payload_sha256 = EXCLUDED.payload_sha256
                                  THEN mb_slice_blobs.created_at ELSE EXCLUDED.created_at END,
                payload_sha256 = EXCLUDED.payload_sha256""",
            (nk, dump_version, author_pubkey, sig, blob_gz, match, relay, contested, payload,
             list(mbids), local))
    return True


def _stored_match(conn, match: str, dump_version: str):
    """(spellings kept for `match` at `dump_version`, one blob of them) —
    one statement, so a sweep or an upsert between two reads cannot part
    the count from the blob."""
    with conn.cursor() as cur:
        cur.execute("""SELECT count(*) OVER (), blob_gz FROM mb_slice_blobs
                        WHERE match_key = %s AND dump_version = %s
                        ORDER BY name_key LIMIT 1""", (match, dump_version))
        row = cur.fetchone()
    return (int(row[0]), bytes(row[1])) if row else (0, None)


def _respelled(blob_gz: bytes, name: str, artist_ids: list) -> bytes:
    """The canonical blob of `name` cut from a stored blob of the same match
    set: only name_key and artists_matched differ, the rows stay as signed."""
    core = json.loads(gzip.decompress(blob_gz))
    core["name_key"] = name_key(name)
    core["artists_matched"] = {name: list(artist_ids)}
    return json.dumps(core, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


# A name MusicBrainz itself spells so — an artist's name or an alias — as the
# slice key folds it: the only keys a dump node keeps a build under. Kept under
# the spelling a requester sent, the cache was a record of who asked what: a
# one-off spelling of an imported history names its owner without any log.
MUSICBRAINZ_NAME_SQL = """(EXISTS (SELECT 1 FROM mb_artist mn_a WHERE lower(mn_a.name) = {nk})
                         OR EXISTS (SELECT 1 FROM mb_artist_alias mn_al WHERE lower(mn_al.name) = {nk}))"""


def _musicbrainz_name(conn, nk: str) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT " + MUSICBRAINZ_NAME_SQL.format(nk="%(nk)s"), {"nk": nk})
        return bool(cur.fetchone()[0])


def _spelled_by_musicbrainz(conn, ids: list) -> Optional[str]:
    """The name MusicBrainz gives the first of the artists `ids` — when that
    name matches exactly those artists (a slice is a closed world per name),
    so a build kept under it answers any spelling of the match set."""
    with conn.cursor() as cur:
        cur.execute("SELECT name FROM mb_artist WHERE id = %s", (ids[0],))
        row = cur.fetchone()
    return row[0] if row and match_artist_ids(conn, row[0]) == ids else None


def _build(conn, name: str, version: str, sign_fn, author_pubkey: str,
           requester: Optional[str], replace: bool) -> Optional[dict]:
    """A dump node's signed slice of `name`, kept when the name is one
    MusicBrainz spells so (MUSICBRAINZ_NAME_SQL) and it replaces this name's
    older blob or is among the first such spellings of its match set — None
    past the build budget, or for a subtree larger than any requester takes.
    Any other spelling is served unkept, cut from a kept blob of its match
    set where one is (_respelled); where none is, the build is kept under
    MusicBrainz's own spelling of the set, so the next ask of either is cut
    from it rather than built again. What is kept is dated to the day: the
    moment of a first ask is no record this node keeps."""
    if not _builds.admit(requester):
        return None
    ids = []
    try:
        ids = match_artist_ids(conn, name)          # may raise DumpBusy
        match = match_key(ids) if ids else None
        kept, twin = _stored_match(conn, match, version) if match else (0, None)
        blob = (_respelled(twin, name, ids) if twin is not None
                else name_blob(name, get_slice_one(conn, name, ids)))
        if len(blob) > BLOB_RAW_MAX:
            # The name stays out of the log: a requester's spelling is no
            # record this node keeps.
            logger.warning("An MB slice of %d bytes, over what requesters take — not served",
                           len(blob))
            return None
        sig = sign_fn(receipt_message_for(blob)).hex()
        # The same answer is the same bytes, whenever it is built
        blob_gz = gzip.compress(blob, mtime=0)
        nk = name_key(name)
        if match and (kept < VARIANTS_PER_MATCH or replace):
            if _musicbrainz_name(conn, nk):
                store_slice_blob(conn, nk, version, author_pubkey, sig, blob_gz,
                                 cap=False, match=match)
            elif twin is None:
                spelled = _spelled_by_musicbrainz(conn, ids)
                if spelled is not None:
                    own = _respelled(blob_gz, spelled, ids)
                    store_slice_blob(conn, name_key(spelled), version, author_pubkey,
                                     sign_fn(receipt_message_for(own)).hex(), gzip.compress(own, mtime=0),
                                     cap=False, match=match)
        return {"dump_version": version, "author_pubkey": author_pubkey,
                "sig": sig, "blob_gz": blob_gz}
    finally:
        _builds.done(requester, counted=bool(ids))


def slice_inventory(conn, own_pubkey: Optional[str] = None) -> tuple:
    """What /health advertises: the blobs this node may pass on, checked or
    not yet — a node holding only unchecked ones must still be asked, or it
    would never check them — and the newest dump version among them, by which a
    requester knows whether to ask here for something later than it holds
    (desktop/p2p/slice_checks.checkable)."""
    from desktop.p2p import slice_checks
    return slice_checks.checkable(conn, "mb", own_pubkey)


def serve_slices(conn, names: list, sign_fn=None,
                 author_pubkey: str = "", requester: Optional[str] = "",
                 own_cert: Optional[tuple] = None, own_pubkey: Optional[str] = None,
                 min_version: Optional[str] = None) -> dict:
    """The shared v4 server body for both surfaces.

    Per name: a dump node answers from its own build — cached, or computed,
    signed and cached on a miss (`sign_fn` present AND a local dump exists),
    within the build budget `requester` (its address) has a share of. Any
    other kept blob answers only once this node checked it against
    MusicBrainz (desktop/p2p/slice_checks.servable); a blob not checked
    lately is `missing` this time and its check is queued. Everything else
    lands in `missing` too — the requester takes misses to the next
    candidate, and so are a name_key asked twice and what ANSWER_MAX_BYTES
    cuts. `min_version`: the requester holds the names' answers and asks for
    those of this dump or a later one; an older one is `missing`, nothing built
    from a dump older than that, and no check queued for it. The entry carries the ORIGINAL author's pubkey, signature and
    certificate (`own_cert` — (certificate, proof) — for this node's own
    build; for a relayed blob, the author's as this node recorded it)."""
    import base64

    from desktop.p2p import slice_checks, slice_trust

    if not isinstance(names, list) or not names \
            or len(names) > MAX_NAMES_PER_REQUEST:
        raise ValueError(f"names must be a list of 1..{MAX_NAMES_PER_REQUEST}")
    if not all(isinstance(n, str) and n.strip() for n in names):
        raise ValueError("names must be non-empty strings")
    if min_version is not None and not slice_checks.is_version(min_version):
        raise ValueError("min_version must be a dump version")

    version = (dump_version_file() or "") if (
        sign_fn is not None and local_dump_available(conn)) else None
    own = (own_pubkey or author_pubkey or "").lower() or None
    slices, missing, answered, size = {}, [], set(), 0
    for name in names:
        nk = name_key(name)
        if size >= ANSWER_MAX_BYTES or nk in answered or not servable_name(name):
            missing.append(name)
            continue
        answered.add(nk)
        entry = cached_slice(conn, nk)
        if entry is not None and entry["local_only"]:
            # Fetched for this node's imported history or its owner's own
            # lookup: no other node is told it holds it.
            entry = None
        if (version is not None and (min_version is None or version >= min_version)
                and (entry is None or entry["dump_version"] != version
                     or entry["author_pubkey"].lower() != own)):
            # A miss, a blob cut from an earlier dump or another author's: built
            # from this one when the budget allows — a stale own blob still
            # beats none.
            built = _build(conn, name, version, sign_fn, author_pubkey,
                           requester, replace=entry is not None)
            entry = built or (entry if entry and entry["author_pubkey"].lower() == own else None)
        if entry is None or (min_version is not None and entry["dump_version"] < min_version):
            missing.append(name)
            continue
        if entry["author_pubkey"].lower() == own:
            cert = own_cert
        else:
            ok = slice_checks.servable(conn, "mb", nk, own)
            if ok is None:
                slice_checks.request_check(conn, "mb", nk)
            cert = slice_trust.author_certificate(conn, entry["author_pubkey"]) if ok else None
        if not cert:
            missing.append(name)
            continue
        blob_b64 = base64.b64encode(entry["blob_gz"]).decode("ascii")
        if slices and size + len(blob_b64) > ANSWER_MAX_BYTES:
            missing.append(name)
            size = ANSWER_MAX_BYTES
            continue
        size += len(blob_b64)
        slices[name] = {
            "dump_version": entry["dump_version"],
            "author_pubkey": entry["author_pubkey"],
            "sig": entry["sig"],
            "blob_gz": blob_b64,
            "author_cert": cert[0],
            "author_proof": cert[1],
        }
    return {"v": PROTOCOL_VERSION, "slices": slices, "missing": missing}


def verify_slice_entry(name: str, entry: dict):
    """Full per-name verification on the receiving side: the author's birth
    certificate is the authority's and names the author (a `pow` one with its
    proof bound to it) → gunzip → hash → author signature → the blob's own
    name_key matches the asked name. Returns (core_dict, blob_gz_bytes,
    certificate, proof) or None. Every hop runs exactly this, against the
    ORIGINAL author's key; what the author is worth here (its penalties, its
    proof's evaluation) is the importer's, on its database."""
    import base64

    from desktop.node_identity import verify_signature
    from desktop.p2p import slice_trust, wire
    try:
        author = entry.get("author_pubkey")
        if not isinstance(author, str) or len(author) != 64:
            return None
        certified = slice_trust.entry_certificate(entry, author)
        if certified is None:
            return None
        blob_gz = base64.b64decode(entry.get("blob_gz") or "")
        blob = wire.gunzip(blob_gz, BLOB_RAW_MAX)
        sig = entry.get("sig") or ""
        if not verify_signature(receipt_message_for(blob),
                                bytes.fromhex(sig), author):
            return None
        core = wire.loads(blob)
        if not isinstance(core, dict) or core.get("name_key") != name_key(name):
            return None
        return core, blob_gz, certified[0], certified[1]
    except Exception:
        return None
