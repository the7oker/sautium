"""
P2P Sync client for Sautium.

Orchestrates enrichment data synchronization from a remote source
(backend API or future P2P peer) into the local database.

Protocol:
  1. Capabilities — GET /health, pick the audio category the peer speaks
  2. Inventory — ask source what enrichment data it has for our tracks
  3. Plan — determine what we need, split into batches
  4. Pull — fetch data batch by batch
  5. Import — verify seals, insert into local PostgreSQL

Audio analysis arrives as SEGMENTS with their seals (author signature →
Merkle proof → Worker timestamp, verified here before any write); the
track-level mean is derived locally — it is a local aggregate, never wire
data (see desktop/p2p/record_sig.py). A lyric's TEXT is deliberately NOT
synced (2026-07-11): verbatim copyrighted text — every node fetches its own
from the public source; its vectors are, since 2026-12-12 (LYRICS-VEC-1):
sealed sets keyed by the text's hash, pulled only by a node that searches
them and whose owner accepted the network's terms, the statement of which
the pull carries (desktop/p2p/terms.py). Nor is anything Last.fm
answered — bios, tags, similars, track stats, genre descriptions (since
2026-09-19): its API terms do not allow redistribution, so that layer is
node-local and every node fetches its own by name.
"""

import base64
import logging
import math
import random
import re
import struct
import time
import unicodedata
import uuid
from datetime import datetime
from functools import partial
from typing import Callable, Iterable, Iterator, Optional

import psycopg2
import psycopg2.extras

from desktop.api_client import BackendAPIClient
from desktop.p2p import intake, load_meter, material, terms, wire
from desktop.p2p import record_sig as rs
from desktop.p2p.master_node import MASTER_PUBKEY_HEX
from desktop.p2p.birth_cert import TRUSTED_AUTHORITIES
from desktop.p2p.bloom import BloomFilter
from desktop.p2p import sync_queries
from desktop.p2p.sync_queries import (CARRY_CATEGORIES, EMPTY_INVENTORY, GRID_WINDOW_S,
                                      MAX_GRID_WINDOWS)

logger = logging.getLogger(__name__)

# Categories and their pull endpoint names. Audio embeddings are pulled as
# sealed `segments` only, from a peer that advertises the capability; a peer
# without it is asked for none (the unsealed mean-vector pull is gone,
# 2026-11-03: its rows took no seal, so a peer chose the vectors a track
# got and nothing named who) — its sealed audio features and instruments
# still.
CATEGORIES = [
    # (category_key_in_inventory, pull_endpoint, uuid_column_hint)
    ("segments", "segments", "track"),
    ("audio_features", "audio-features", "track"),
    ("instruments", "instruments", "track"),
    # only where the walk pulls them (sync_queries.pulls_lyrics) from a peer
    # that serves them (`lyrics-vectors`)
    ("lyrics", "lyrics-vectors", "track"),
]

# Pull category -> record kind. Membership in this map is what makes a category
# verified; a new enrichment category is unverified until it appears here, which
# is the failure mode we want (visible, not silent).
_ENRICHMENT_KIND_BY_CATEGORY = {"track_mbids": "track_mbid"}

DEFAULT_BATCH_SIZE = 500
# A segments batch is K=12..24 vectors + proofs per track (~50KB) — keep the
# per-request payload in the single-digit-MB range.
SEGMENT_PULL_BATCH = 100
# Both server implementations reject inventory requests above 10k UUIDs —
# the client slices its library and merges the responses.
INVENTORY_CHUNK = 10_000

# The import gate's rules a refusal is remembered under (sync_refusals) as a
# revision: a refusal is the verdict of the rules that made it, so it stands
# only under the same revision. Moved with any change to those rules — the
# grid (GRID_VERSION, GRID_WINDOW_S, MAX_GRID_WINDOWS, _on_the_grid's window
# over), a segment's dimensions or its unit band, since 2026-12-15 a lyric
# set's text rule (LYRICS_TEXT_RULE) and its vectors' dimensions, and since
# 2026-12-21 the one model a segment is of (record_sig.SEGMENT_MODEL_UUID: a
# release pinning another CLAP moves it, or the bundles of the new model
# refused before would stay refused);
# tests/p2p/test_sync_refusals_db.py pins them beside it —, and the records
# refused before are then asked for again.
GATE_REV = 1

# What the columns a bundle lands in hold: vector(512) for the mean and each
# segment, VARCHAR(100) for its model's name. No node stores another, so
# only a crafted answer carries one, and it drops at the gate rather than
# failing the page in the database.
VECTOR_DIM = 512
MODEL_NAME_CHARS = 100


def _on_the_grid(segments, duration) -> bool:
    """A bundle's segments fit the canonical grid of the duration its seals
    declare: indices unique, each inside it, no more of them than it has
    windows. One window over: the declared duration is the file's tag,
    rounded, and the grid is cut from the decoded audio, which can run past
    a ten-second boundary."""
    if not isinstance(segments, list) or not segments:
        return False
    if duration is None:
        windows = MAX_GRID_WINDOWS
    elif isinstance(duration, int) and not isinstance(duration, bool) and duration > 0:
        windows = min(max(1, duration // GRID_WINDOW_S) + 1, MAX_GRID_WINDOWS)
    else:
        return False
    idx = [s.get("i") if isinstance(s, dict) else None for s in segments]
    return (len(idx) <= windows and len(set(idx)) == len(idx)
            and all(isinstance(i, int) and not isinstance(i, bool) and 0 <= i < windows
                    for i in idx))


# A segment is a unit vector: what the scores derived from it assume
# (zero_shot_derive in 001_initial.sql, whose band this mirrors — a bundle
# outside it derives none there). Every analyser normalizes in float32,
# within 1.5e-7 of 1 as measured on CUDA bf16, x86 and ARM; one normalizing
# in bf16 would stay within 0.8 %. A seal says who made a vector, not that
# it is one a node can use. The node's own passes hold what they save to
# the same band (backend/embeddings.py _persist_analysis), so a node whose
# analysis went wrong saves no embedding there and never seals what every
# peer refuses.
UNIT_NORM = (0.99, 1.01)


def is_unit(values: list) -> bool:
    return UNIT_NORM[0] <= math.sqrt(math.fsum(x * x for x in values)) <= UNIT_NORM[1]


# Mirrors backend/uuid_utils.embedding_model_uuid (desktop must not import
# the backend package): a model's id is the uuid5 of its name alone.
_NAMESPACE = uuid.UUID("adc1ec0b-2c81-5e26-9938-a369c6f7a5e1")


def model_uuid(name: str) -> str:
    key = " ".join(unicodedata.normalize("NFC", name.strip().lower()).split())
    return str(uuid.uuid5(_NAMESPACE, f"embedding_model:{key}"))


def _names_its_model(item: dict) -> bool:
    """The bundle's model id is its model name's: the importer makes the
    embedding_models row from the pair, and a name under another id would
    hold that name against the node's own model."""
    name, given = item.get("model_name"), item.get("model_uuid")
    return (isinstance(name, str) and isinstance(given, str)
            and given.lower() == model_uuid(name))


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_uuid(value) -> bool:
    """A uuid in its one canonical text, lower case: every lookup the import
    makes by it is by that text."""
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except ValueError:
        return False


# The fields of a features record and the kind of value each holds: the
# gate's one table of them, in the order the record's seal hashes them
# (record_sig.FEATURE_ORDER), which the features import also writes its
# columns from. A field of another kind drops its item at the gate. A number
# is a float: its column is float8, which hands every value back as one, so
# a record sealed over an int (120 where the column gives 120.0) would verify
# here and be re-served under a hash its seal does not bind.
_FLOAT, _TEXT, _SCORES = "float", "text", "scores"
FEATURE_FIELDS = {
    "bpm": _FLOAT, "key": _TEXT, "mode": _TEXT, "key_confidence": _FLOAT,
    "energy": _FLOAT, "energy_db": _FLOAT, "brightness": _FLOAT,
    "dynamic_range_db": _FLOAT, "zero_crossing_rate": _FLOAT,
}
# The instruments record's one field, the same way: the tagger's raw score
# per label (record_sig.canonical_instruments_blob). The readers threshold
# it with `->>` and a cast, so a label is a short text and a score a number
# in 0..1 — anything else would fail a reader's query, not its own import —
# and there are at most INSTRUMENT_LABELS of them (the tagger knows fewer
# than a hundred and stores its top twenty). A negative zero is no score:
# JSONB's numeric keeps no sign of zero, so the row would be re-served under
# a hash its seal does not bind. An empty map is a record.
INSTRUMENT_FIELDS = {"instruments": _SCORES}
INSTRUMENT_LABELS = 128
INSTRUMENT_LABEL_CHARS = 64
_RECORD_FIELDS = {"features": FEATURE_FIELDS, "instruments": INSTRUMENT_FIELDS}
# The newest methodology a record of each kind may carry: the one this
# release computes (record_sig).
_NEWEST_ANALYSIS = {"features": rs.FEATURES_ANALYSIS_VERSION,
                    "instruments": rs.INSTRUMENTS_ANALYSIS_VERSION}
# The per-track record kinds the import gate takes: their table, their
# fields, the bytes their seal hashes and the payload it signs.
_RECORD_KINDS = {
    "features": ("audio_features", FEATURE_FIELDS, rs.canonical_features_blob,
                 rs.features_payload),
    "instruments": ("track_instruments", INSTRUMENT_FIELDS,
                    lambda item: rs.canonical_instruments_blob(item["instruments"]),
                    rs.instruments_payload),
}


def _is_number(value) -> bool:
    return _is_int(value) or (isinstance(value, float) and math.isfinite(value))


def _of_kind(kind: str, value) -> bool:
    """A value the column of its field's kind takes: a finite float, a text
    with no NUL, or none; for the scores, a map of label to score."""
    if kind == _SCORES:
        return (isinstance(value, dict) and len(value) <= INSTRUMENT_LABELS
                and all(isinstance(label, str) and 0 < len(label) <= INSTRUMENT_LABEL_CHARS
                        and "\x00" not in label and _is_number(score) and 0 <= score <= 1
                        and math.copysign(1, score) > 0
                        for label, score in value.items()))
    if value is None:
        return True
    if kind == _FLOAT:
        return isinstance(value, float) and math.isfinite(value)
    return isinstance(value, str) and "\x00" not in value


def _well_formed(item: dict, kind: str) -> Optional[str]:
    """Why an analysis item of `kind` (segments — a bundle —, features,
    instruments) is not one this node stores, or None — and then its
    provenance is normalised in place to the declaration its row is keyed
    by, exactly as the seal binds it: the fingerprint a string no longer
    than fpcalc's window can make (material.MAX_FINGERPRINT_CHARS; every
    later registration on its track compares with it), the duration whole
    seconds within a day or none, the grid the one this build makes — a
    bundle of another is refused (every segment seal binds it), a record's
    is ignored (no features or instruments seal binds it, so it must not
    move the row). `is_lossless` is the author's unsigned claim, kept when
    it is one. A record's methodology is no newer than this release computes
    (_NEWEST_ANALYSIS), and its fields are typed by its table
    (FEATURE_FIELDS, INSTRUMENT_FIELDS). A field of another type drops its
    item, never the batch."""
    bundle = kind == "segments"
    if not _is_uuid(item.get("track_uuid")):
        return "no track uuid"
    prov = item.get("provenance")
    if not isinstance(prov, dict):
        return "no material declaration"
    fp, duration = prov.get("chromaprint"), prov.get("duration_seconds")
    grid = prov.get("grid_version")
    if not isinstance(fp, str) or not fp:
        return "no fingerprint"
    if len(fp) > material.MAX_FINGERPRINT_CHARS:
        return "a fingerprint longer than fpcalc's window can make"
    if duration is not None and not (_is_int(duration) and 0 < duration <= 24 * 3600):
        return "a duration that is not whole seconds"
    if bundle and grid is not None and not (_is_int(grid) and grid == rs.GRID_VERSION):
        return "a grid this build does not make"
    version = item.get("analysis_version", 1)
    if not (_is_int(version) and 0 < version < 2 ** 15):
        return "an analysis version that is not one"
    if version > _NEWEST_ANALYSIS.get(kind, version):
        return "a methodology this release does not compute"
    if bundle and not (_is_uuid(item.get("model_uuid"))
                       and isinstance(item.get("model_name", ""), str)
                       and len(item.get("model_name", "")) <= MODEL_NAME_CHARS):
        return "no model"
    for field, of in _RECORD_FIELDS.get(kind, {}).items():
        if not _of_kind(of, item.get(field)):
            return f"a {field} that is not one"
    lossless = prov.get("is_lossless")
    item["provenance"] = {"chromaprint": fp, "duration_seconds": duration,
                          "grid_version": rs.GRID_VERSION,
                          "is_lossless": lossless if isinstance(lossless, bool) else None}
    return None


_KEY_TEXT, _SIGNATURE_TEXT = re.compile(r"[0-9a-f]{64}"), re.compile(r"[0-9a-f]{128}")


def _signed_as_written(author, signature) -> bool:
    """A key and a signature as every node writes them. They are stored as they
    came, into columns of that width, and verifying reads less than it is
    given: bytes.fromhex skips spaces."""
    return (isinstance(author, str) and bool(_KEY_TEXT.fullmatch(author))
            and isinstance(signature, str) and bool(_SIGNATURE_TEXT.fullmatch(signature)))


def _sealed(payload: bytes, signature, author, proof, root, batch_ok) -> bool:
    """A record's seal checks out end to end — author signature, Merkle
    proof, Worker timestamp — and every field of it is of its type. The proof
    as it came, for it is stored so: a batch of one record has an empty one,
    never none."""
    try:
        return bool(_signed_as_written(author, signature)
                    and rs.verify(payload, signature, author)
                    and rs.verify_proof(rs.record_leaf(signature), proof, root)
                    and batch_ok(root))
    except (TypeError, ValueError, AttributeError):
        return False


def _binding_malformed(item: dict) -> Optional[str]:
    """Why a track↔recording binding is not one this node stores, or None,
    read before its seal: an author may sign anything, and what it signed
    goes into the row as it is. Its time by the rule for every time a peer
    names (wire.peer_time): one PostgreSQL keeps and no reader of ours can
    make a date of would stop every pull of a page that holds it."""
    if not (_is_uuid(item.get("track_uuid")) and _is_uuid(item.get("recording_mbid"))):
        return "no track or no recording"
    try:
        wire.peer_time(item.get("fetched_at"))
    except wire.WireError as e:
        return str(e)
    return None


def _is_digest(value) -> bool:
    return (isinstance(value, str) and len(value) == 32
            and all(c in "0123456789abcdef" for c in value))


def _seals_digest(pieces: list) -> Optional[str]:
    """The digest of the seals `pieces` were handed with — a bundle's
    segments, a lyric set's chunks —, as the inventory that offered them
    computes it (sync_queries.seals_digest)."""
    seals = [(s.get("i"), s.get("signature"), s.get("batch_root")) for s in pieces]
    if not all(isinstance(i, int) and isinstance(sig, str) and isinstance(root, str)
               for i, sig, root in seals):
        return None
    try:
        return sync_queries.seals_digest(seals)
    except UnicodeEncodeError:
        return None


def _authored_digest(item: dict, batch_ok) -> Optional[str]:
    """The digest of a bundle's seals when every segment of it was sealed by
    its author over exactly what it was handed with — its index, its vector,
    the provenance and the model its seal names —, else None. A refusal on
    those alone (off the grid, dimensions, the unit band) is then a verdict
    on the author's own bundle, which any peer serving its seals serves
    unchanged: the seals are its digest, the very ones checked here and no
    list beside them. A bundle whose seals do not check out may have been
    altered on the way, under seals copied from the real one, and a field no
    seal covers (its model's name, its analysis version) may be too."""
    prov = item.get("provenance")
    segments = item.get("segments")
    # no more seals than a bundle ever holds: a peer padding one with copies of
    # a genuine segment costs no more verifications than that
    if not (isinstance(prov, dict) and isinstance(segments, list)
            and 0 < len(segments) <= MAX_GRID_WINDOWS):
        return None
    try:
        for s in segments:
            payload = rs.segment_payload(
                s.get("author_pubkey") or "", item["track_uuid"], prov["chromaprint"],
                prov["duration_seconds"], item["model_uuid"], s["i"],
                rs.vector_hash(base64.b64decode(s["v"], validate=True)),
                grid_version=prov["grid_version"])
            if not _sealed(payload, s.get("signature"), s.get("author_pubkey"),
                           s.get("proof"), s.get("batch_root"), batch_ok):
                return None
    except (KeyError, ValueError, TypeError, AttributeError, struct.error):
        return None
    return _seals_digest(segments)


def _is_hex(value, length: int) -> bool:
    return (isinstance(value, str) and len(value) == length
            and all(c in "0123456789abcdef" for c in value))


def _is_pubkey(value) -> bool:
    return _is_hex(value, 64)


def lyric_set_replaces(held, author: str, sealed_at: int) -> bool:
    """Whether an author's sealed lyric set of a track replaces what this
    node holds of it — `held` None (nothing held) or (first-hand, author,
    the unix time of its newest stamp; None when unstamped): a first-hand
    set is never replaced; an imported one by its own author's newer set, or
    by the master's where it is another author's; else the first kept stays
    (LYRICS-1 § 5.2, no churn)."""
    if held is None:
        return True
    first_hand, held_author, held_at = held
    if first_hand:
        return False
    if author == held_author:
        return held_at is None or sealed_at > held_at
    master = MASTER_PUBKEY_HEX.lower()
    return author == master and held_author != master


def _unix(worker_date: str) -> int:
    return int(datetime.fromisoformat(worker_date.replace("Z", "+00:00")).timestamp())


def _lyric_set_refused(item: dict, accepted: int, batch_ok) -> Optional[tuple]:
    """Why a lyric vector set is not one this node takes, or None: its
    track, its author, the model it was made by (the revision and the record
    version are in every seal), the text's hash and rule, the precision, the
    chunks — all of them, each its dimension and on the unit sphere —, a
    terms version no newer than this node's owner accepted (`accepted`), and
    every chunk's seal end to end. A field of another type drops the set.
    The reason comes with whether the rule read what the seals cover alone
    (a text rule, a vector's dimension, the unit sphere): a refusal to be
    remembered when every seal checks out (_lyric_set_authored_digest). Never a
    seal that does not check out: a peer may have altered what it serves
    under the real seals, or serve it wrong — a holder's -0 values until
    LYRIC-SEALS-1 (B-463) —, and its next offer is asked for again."""
    if not _is_uuid(item.get("track_uuid")):
        return "no track uuid", False
    author = item.get("author_pubkey")
    if not _is_pubkey(author):
        return "no author", False
    if item.get("model_uuid") != rs.LYRICS_MODEL_UUID:
        return "a model this node does not search with", False
    sha = item.get("text_sha256")
    if not _is_hex(sha, 64):
        return "no text hash", False
    if not (_is_int(item.get("text_rule")) and item["text_rule"] == rs.LYRICS_TEXT_RULE):
        return "a text rule this build does not cut", True
    if item.get("precision") is not None and item.get("precision") not in rs.LYRICS_PRECISIONS:
        return "a precision the record does not name", False
    chunks, version = item.get("chunks"), item.get("terms_version")
    if not (_is_int(chunks) and 0 < chunks <= rs.LYRICS_MAX_CHUNKS):
        return "a chunk count that is not one", False
    if not (_is_int(version) and version > 0):
        return "no terms version", False
    if version > accepted:
        return "terms newer than this node's owner accepted", False
    vectors = item.get("vectors")
    if not (isinstance(vectors, list) and len(vectors) == chunks
            and all(isinstance(v, dict) for v in vectors)
            and sorted(v.get("i") for v in vectors if _is_int(v.get("i"))) == list(range(chunks))):
        return "not every chunk of its set", False
    if not all(_is_hex(v.get("signature"), 128) and _is_hex(v.get("batch_root"), 64)
               for v in vectors):
        return "a seal not written as one", False
    try:
        for v in vectors:
            raw = base64.b64decode(v["v"], validate=True)
            if len(raw) != 2 * rs.LYRICS_DIM:
                return "a vector of another dimension", True
            values = rs.halfvec_from_bytes(raw)
            if not (all(math.isfinite(x) for x in values) and is_unit(values)):
                return "a vector off the unit sphere", True
            payload = rs.lyrics_vector_payload(
                author, item["track_uuid"], sha, rs.LYRICS_TEXT_RULE, rs.LYRICS_MODEL_UUID,
                rs.LYRICS_MODEL_REVISION, item.get("precision"), v["i"], chunks,
                rs.vector_hash(raw), version)
            if not _sealed(payload, v.get("signature"), author, v.get("proof"),
                           v.get("batch_root"), batch_ok):
                return "seal invalid", False
    except (KeyError, ValueError, TypeError, struct.error):
        return "a vector that is not one", False
    return None


def _lyric_set_authored_digest(item: dict, batch_ok) -> Optional[str]:
    """The digest of a lyric set's seals when every chunk of it was sealed by
    its author over exactly what it was handed — the fields as the item
    names them, its text rule among them, and each chunk's bytes — and the
    whole set is there, else None (_authored_digest, for a segment bundle).
    A refusal on what those seals cover is then a verdict on the author's own
    set, which any peer serving its seals serves unchanged."""
    vectors, chunks = item.get("vectors"), item.get("chunks")
    if not (isinstance(vectors, list) and _is_int(chunks) and len(vectors) == chunks
            and all(isinstance(v, dict) for v in vectors)
            and sorted(v.get("i") for v in vectors if _is_int(v.get("i"))) == list(range(chunks))
            and _is_int(item.get("text_rule"))):
        return None
    author = item.get("author_pubkey")
    try:
        for v in vectors:
            payload = rs.lyrics_vector_payload(
                author, item["track_uuid"], item["text_sha256"], item["text_rule"],
                rs.LYRICS_MODEL_UUID, rs.LYRICS_MODEL_REVISION, item.get("precision"), v["i"],
                chunks, rs.vector_hash(base64.b64decode(v["v"], validate=True)),
                item["terms_version"])
            if not _sealed(payload, v.get("signature"), author, v.get("proof"),
                           v.get("batch_root"), batch_ok):
                return None
    except (KeyError, ValueError, TypeError, AttributeError, struct.error):
        return None
    return _seals_digest(vectors)


def _item_write(cur, what: str, track: str, write: Callable[[], None]) -> bool:
    """Run one item's writes under a savepoint: a value the database refuses
    (an enum, a check, a range) drops that item, logged, never its batch."""
    cur.execute("SAVEPOINT import_item")
    try:
        write()
    except (psycopg2.DataError, psycopg2.IntegrityError) as e:
        cur.execute("ROLLBACK TO SAVEPOINT import_item")
        cur.execute("RELEASE SAVEPOINT import_item")
        logger.warning("sync import: dropping %s %s — %s", what, track[:8],
                       str(e).splitlines()[0])
        return False
    cur.execute("RELEASE SAVEPOINT import_item")
    return True


def _page_write(cur, what: str, items: list, page: Callable[[], None],
                one: Callable[[dict], None]) -> int:
    """Write a page of items under one savepoint; only when the database
    refuses a value in it, write the page again item by item, each under its
    own (_item_write). A page is one subtransaction, not one per item —
    beyond 64 in one transaction PostgreSQL's per-session cache of them
    overflows and every concurrent snapshot pays. Returns the items written."""
    cur.execute("SAVEPOINT import_page")
    try:
        page()
    except (psycopg2.DataError, psycopg2.IntegrityError):
        cur.execute("ROLLBACK TO SAVEPOINT import_page")
        cur.execute("RELEASE SAVEPOINT import_page")
        return sum(_item_write(cur, what, it["track_uuid"], lambda it=it: one(it))
                   for it in items)
    cur.execute("RELEASE SAVEPOINT import_page")
    return len(items)


def batch_roots(item: dict) -> set:
    """The Merkle roots an item's seals name — a bundle's per segment, a
    lyric set's per chunk."""
    pieces = item.get("segments", item.get("vectors"))      # a bundle's, a lyric set's
    named = ([s.get("batch_root") for s in pieces if isinstance(s, dict)]
             if isinstance(pieces, list) else [item.get("batch_root")])
    return {r for r in named if isinstance(r, str)}


def seal_authors(item: dict) -> set:
    """The authors an item's seals name — a bundle's per segment."""
    segments = item.get("segments")
    named = ([s.get("author_pubkey") for s in segments if isinstance(s, dict)]
             if isinstance(segments, list) else [item.get("author_pubkey")])
    return {a.lower() for a in named if isinstance(a, str)}


def _track_of(row) -> Optional[str]:
    track = row if isinstance(row, str) else row[0] if isinstance(row, list) and row else None
    return track if isinstance(track, str) else None


def _asked(rows, asked: set) -> list:
    """The inventory rows that name a track asked about: a plain uuid, or a
    row whose first field is one. A peer's word about any other track is no
    answer to the question."""
    return [r for r in rows if _track_of(r) in asked]


def answer_to(result: dict, asked: set) -> dict:
    """The part of a pull answer about the tracks asked, with the Worker
    timestamps those items' seals name and no others."""
    items = [it for it in result.get("items") or []
             if isinstance(it, dict) and _track_of(it.get("track_uuid")) in asked]
    roots = set().union(*(batch_roots(it) for it in items))
    batches = result.get("batches")
    batches = batches if isinstance(batches, dict) else {}
    return {**result, "items": items,
            "batches": {r: batches[r] for r in roots if r in batches}}


# A fetched holdings filter is used as-is for this long before the peer's
# version is even compared: a peer's version moves with every analysis
# pass it runs (the counts of both analysis tables are in it), and the syncs that
# follow a minting burst come minutes apart — refetching a filter that is
# 99.9% the same for each of them is the waste the filter exists to avoid.
# Staleness costs nothing but a delay: an element the peer gained since
# the fetch is missed until the next refresh, never answered wrongly.
HOLDINGS_MAX_AGE_S = 15 * 60


class Gaps:
    """What a peer is asked about: tracks this node lacks analysis for, each
    marked CORE (an engaged artist's, asked of every peer) or phantom BULK,
    read as batches of (track, core) as often as a run has a peer to ask.
    This one holds its tracks in a list (the tracks written since a peer's
    note, a test's); the walk's full set streams from PostgreSQL a batch at
    a time (sync_walk.HeldGaps), so a run never holds millions of ids."""

    def __init__(self, core: Iterable[str] = (), bulk: Iterable[str] = ()):
        # in random order: core first would make the first requests the core
        self._rows = [(t, True) for t in core] + [(t, False) for t in bulk]
        random.shuffle(self._rows)
        self.total = len(self._rows)
        self.core_n: Optional[int] = sum(1 for _, c in self._rows if c)

    def batches(self) -> Iterator[list[tuple[str, bool]]]:
        if self._rows:
            yield self._rows

    def tracks(self) -> Iterator[str]:
        for batch in self.batches():
            for track, _core in batch:
                yield track

    def said(self) -> str:
        """The make-up of the set for a log line: core and bulk once known."""
        if self.core_n is None:
            return f"{self.total} tracks"
        bulk = self.total - self.core_n
        return f"{self.core_n} core" + (f" + {bulk} phantom-bulk" if bulk else "") + " tracks"

    def close(self) -> None:
        pass


def _chunks(tracks: Iterable[str], size: int) -> Iterator[list[str]]:
    """`tracks` in lists of at most `size`, each in random order: a request's
    order says nothing of which of its tracks are core. Which tracks share a
    request is the stream's order — the walk's is by track id, a hash of the
    music (sync_queries.gap_tracks_sql), so no sample of engagement either."""
    chunk: list[str] = []
    for track in tracks:
        chunk.append(track)
        if len(chunk) == size:
            random.shuffle(chunk)
            yield chunk
            chunk = []
    if chunk:
        random.shuffle(chunk)
        yield chunk


class SharingOff(Exception):
    """The owner turned P2P sharing off while a pull went on: nothing more is
    asked of the peer."""


def capabilities_of(health: Optional[dict]) -> set:
    """What a peer's /health says it speaks, read as a stranger's answer."""
    named = (health or {}).get("capabilities")
    return {c for c in named if isinstance(c, str)} if isinstance(named, list) else set()


def holdings_key(api) -> tuple:
    """Whose filter a cached holdings entry is: the node's key AND its
    address — nodes of one account share a key and hold different things."""
    return (api.peer_pubkey, api.base_url)


def holdings_filters(payload: dict) -> dict:
    """A peer's /api/sync/holdings answer (not the "unchanged" stub) as the
    cached form `holdings_cache` keeps: its version, when it was fetched, the
    tracks filter, the instruments filter and the lyrics filter (each None
    when it publishes none).
    ValueError for a filter that does not parse."""
    version = payload["version"]
    if not isinstance(version, str) or len(version) > sync_queries.VERSION_CHARS:
        raise ValueError("a version that is not one")
    held = BloomFilter.from_dict(payload.get("tracks"))
    instruments = (BloomFilter.from_dict(payload["instruments"])
                   if "instruments" in payload else None)
    lyrics = BloomFilter.from_dict(payload["lyrics"]) if "lyrics" in payload else None
    return {"version": version, "fetched_at": time.time(),
            "tracks": held, "instruments": instruments, "lyrics": lyrics}


class SyncClient:
    """Synchronizes enrichment data from a remote source into local DB."""

    def __init__(
        self,
        api_client: Optional[BackendAPIClient],
        db_dsn: str,
        batch_size: int = DEFAULT_BATCH_SIZE,
        progress_cb: Optional[Callable[[str], None]] = None,
        holdings_cache: Optional[dict] = None,
        deliverer: Optional[str] = None,
        carried: Optional[Callable[[dict, str, str], None]] = None,
        run_cache: Optional[dict] = None,
        sharing_enabled: Callable[[], bool] = lambda: True,
        hold: Optional[Callable[[], None]] = None,
        searches_lyrics: Callable[[], bool] = lambda: False,
        taking: Optional[intake.Intake] = None,
    ):
        # api_client is None on the receiving side of a push: the payload
        # arrives instead of being fetched, but it goes through the same
        # verify-and-import gate (see import_pushed). Who delivered a
        # payload, and where its authors' certificates go as `carried`
        # sightings: on a pull the peer's TLS-bound key and this node's
        # PeerIdentity sink; on a push what the server passes (_deliverer).
        self.api = api_client
        self.db_dsn = db_dsn
        # A pull's wait while HQPlayer plays here (load_meter.listening): the
        # walk's own, which keeps the wait out of the peer's session and the
        # run's deadline (SyncWalk._hold_for_music)
        self._hold = hold or load_meter.listening.hold
        self.batch_size = batch_size
        self.progress_cb = progress_cb
        self._delivered_by = (deliverer.lower(), carried) if deliverer and carried else None
        # holdings_key(peer) -> {"version", "tracks": BloomFilter}: the
        # peers' published holdings, kept by the manager across runs (process
        # lifetime) and refreshed by version.
        self.holdings_cache = holdings_cache if holdings_cache is not None else {}
        # The version of the filter this sync's inventory was tested against;
        # None when it asked the peer directly (no filter, or a smaller ask).
        self.tested_version: Optional[str] = None
        # What a walk run reads of this node's holdings once for all the
        # peers it asks (the walk passes one per run): the peers are asked
        # one at a time, and a read gone stale meanwhile only routes a track
        # by the broader test.
        self.run_cache = run_cache if run_cache is not None else {}
        self._conn: Optional[psycopg2.extensions.connection] = None
        # The walk's "P2P sharing" switch, read before every request a pull
        # makes (_ask): turned off mid-session, nothing more is asked. On
        # where nothing is asked — a push or a bundle arriving.
        self._sharing_enabled = sharing_enabled
        self._pulled: dict = {}        # what the pull under way imported, per category
        # The walk run's account of what it takes from peers (intake.Intake),
        # asked before every page of a pull. None where nothing is pulled
        self._taking = taking
        # Whether this node searches lyrics (sync_walk.SyncWalk's
        # searches_lyrics); run_sync reads with it whether this pull asks for
        # lyric vectors (sync_queries.pulls_lyrics) — and of a peer that
        # serves them
        self._searches_lyrics = searches_lyrics
        self.lyrics = False
        # Filled by run_sync's capability probe; the caller reads it to
        # decide whether this peer can also be pushed to.
        self.peer_capabilities: set[str] = set()

    def _progress(self, msg: str):
        logger.info(msg)
        if self.progress_cb:
            self.progress_cb(msg)

    def _get_conn(self) -> psycopg2.extensions.connection:
        """Get or reuse a single DB connection."""
        if self._conn is None or self._conn.closed:
            self._conn = psycopg2.connect(self.db_dsn)
            self._conn.autocommit = False
        return self._conn

    def _close_conn(self):
        if self._conn and not self._conn.closed:
            self._conn.close()
            self._conn = None

    # The existence check is bounded by the INVENTORY, never by the
    # table: a filled node holds millions of rows per category and a run
    # asks about a few thousand — reading the whole table per category,
    # per peer, per run was seconds of pure waste on every sync.

    def _held_records(self, table: str, candidates) -> dict[str, tuple[int, bool]]:
        """Of `candidates`, uuid -> (local analysis_version, first-hand) of
        the record of `table` (audio_features, track_instruments) this node
        holds (sync_queries.HELD_RECORD): its own, or sealed. An imported
        row whose seal a shed removed is a gap."""
        candidates = list(candidates)
        if not candidates:
            return {}
        conn = self._get_conn()
        with conn.cursor() as cur:
            cur.execute(f"""SELECT a.track_id::text, a.analysis_version,
                                   s.id IS NOT NULL AND NOT s.imported
                              FROM {table} a
                              LEFT JOIN analysis_sources s ON s.id = a.analysis_source_id
                             WHERE a.track_id = ANY(%s::uuid[])
                               AND {sync_queries.HELD_RECORD}""", [candidates])
            return {row[0]: (row[1], row[2]) for row in cur.fetchall()}

    def _lacking_only_instruments(self) -> set:
        """The tracks whose one want from a peer is their instruments: their
        segments held (a held grid is never replaced), a features record no
        pull would replace — first-hand, or sealed at the newest methodology
        (sync_queries.KEPT_RECORD) — and no instruments. Read from what is
        held, never from an asked list the phantom bulk makes millions long,
        once per walk run (run_cache)."""
        if "lacking_only_instruments" not in self.run_cache:
            conn = self._get_conn()
            with conn.cursor() as cur:
                # HOLDS_INSTRUMENTS names its own `a` and `s`: the track is
                # read from the CTE, never from an alias the subquery shadows.
                kept = sync_queries.KEPT_RECORD.format(v=_NEWEST_ANALYSIS["features"])
                cur.execute(f"""WITH sonic AS (
                                    SELECT a.track_id FROM audio_features a
                                      LEFT JOIN analysis_sources s ON s.id = a.analysis_source_id
                                     WHERE {kept}
                                       AND {sync_queries.HOLDS_SEGMENTS.format(t="a.track_id")})
                                SELECT x.track_id::text FROM sonic x
                                 WHERE NOT {sync_queries.HOLDS_INSTRUMENTS.format(t="x.track_id")}""")
                self.run_cache["lacking_only_instruments"] = {row[0] for row in cur.fetchall()}
        return self.run_cache["lacking_only_instruments"]

    def _audio_kept(self) -> set:
        """The tracks whose audio analysis no pull would add to or replace:
        segments held (a held grid is never replaced), features and
        instruments this node's own or sealed at the newest methodology
        (sync_queries.KEPT_RECORD). Once per walk run (run_cache)."""
        if "audio_kept" not in self.run_cache:
            conn = self._get_conn()
            with conn.cursor() as cur:
                features = sync_queries.KEPT_RECORD.format(v=_NEWEST_ANALYSIS["features"])
                instruments = sync_queries.KEPT_RECORD.format(v=_NEWEST_ANALYSIS["instruments"])
                # each EXISTS names its own `a` and `s`: the track is read
                # from the CTE, as _lacking_only_instruments reads it
                cur.execute(f"""WITH sonic AS (
                                    SELECT a.track_id FROM audio_features a
                                      LEFT JOIN analysis_sources s ON s.id = a.analysis_source_id
                                     WHERE {features}
                                       AND {sync_queries.HOLDS_SEGMENTS.format(t="a.track_id")})
                                SELECT x.track_id::text FROM sonic x
                                 WHERE EXISTS (SELECT 1 FROM track_instruments a
                                                 LEFT JOIN analysis_sources s
                                                        ON s.id = a.analysis_source_id
                                                WHERE a.track_id = x.track_id AND {instruments})""")
                self.run_cache["audio_kept"] = {row[0] for row in cur.fetchall()}
        return self.run_cache["audio_kept"]

    def _lyrics_kept(self) -> set:
        """The tracks whose lyric set this peer would not replace short of an
        inventory's word (sync_queries.HELD_LYRICS): asking the master, this
        node's own and the master's — another author's set is the master's
        to replace; asking anyone else, every set held — another author
        replaces none, and an author's own newer set the walk does not hunt
        (it fills gaps). Once per walk run for each (run_cache)."""
        master = (self.api.peer_pubkey or "").lower() == MASTER_PUBKEY_HEX.lower()
        key = "lyrics_kept_by_master" if master else "lyrics_kept"
        if key not in self.run_cache:
            conn = self._get_conn()
            with conn.cursor() as cur:
                cur.execute(f"""SELECT DISTINCT l.track_id::text FROM lyrics_embeddings l
                                 WHERE {sync_queries.HELD_LYRICS}
                                   AND (NOT %s OR NOT l.imported OR l.author_pubkey = %s)""",
                            (master, MASTER_PUBKEY_HEX.lower()))
                self.run_cache[key] = {row[0] for row in cur.fetchall()}
        return self.run_cache[key]

    def run_sync(self, gaps: Gaps) -> dict:
        """
        Run full synchronization of `gaps` (Gaps: the core — tracks of
        engaged artists — and the phantom bulk).

        Core and bulk are priced the same way against the peer's holdings
        filter: one filter download and a handful of exact questions about
        the hits when the ask is bigger than the filter, the exact
        inventory otherwise.

        Returns:
            dict with sync statistics per category.
        """
        self._pulled = {}
        try:
            return self._run_sync_inner(gaps)
        except SharingOff:
            self._progress("P2P sharing is off — nothing more is asked of this peer.")
            return {**self._pulled, "error": "sharing_off"}
        except intake.Closed as e:
            # What came stays imported, and the next run asks for the rest. A
            # peer that spent its own share is told by its count alone: one
            # none of whose records passed the gate had nothing for us
            self._progress(f"  nothing more is taken from this peer in this run: {intake.SAID[e.why]}")
            return {**self._pulled, **({} if e.why == "peer_budget" else {"error": e.why})}
        finally:
            self._close_conn()

    def _run_sync_inner(self, gaps: Gaps) -> dict:
        if not gaps.total:
            self._progress("No tracks to sync.")
            return {"total_tracks": 0}

        self._progress(f"Syncing analysis for {gaps.said()}...")

        # Step 2: Capability probe — does the peer serve sealed segments?
        health = self.api.get_health() or {}
        self.peer_capabilities = capabilities_of(health)
        use_segments = "segments" in self.peer_capabilities
        if not use_segments:
            self._progress(
                "  peer has no `segments` capability — no embeddings from it")
        self.lyrics = ("lyrics-vectors" in self.peer_capabilities
                       and sync_queries.pulls_lyrics(self._get_conn(), self._searches_lyrics()))

        # Step 3: Inventory — what the peer holds of our gaps, core and bulk
        # alike: the exact inventory when our ask weighs less than the
        # peer's holdings filter (or the peer publishes none), otherwise
        # the filter — fetched once per version, tested locally — and the
        # exact inventory only about the hits. Until 2026-09-08 the core
        # was always asked in full: a 3M-track master paid 48 exact
        # requests per peer per run for what the filter answers in a
        # second. The core and the bulk ride the same requests, in random
        # order within each (_chunks), so a request's order or its chunk
        # does not tell which tracks this node owns or listened to.
        inventory = self._holdings_inventory(health, gaps)
        if inventory is None:
            self._progress("Inventory request failed.")
            return {"error": "inventory_failed"}

        # Step 4: Filter out what we already have locally
        needed = self._compute_needed(inventory, use_segments)

        # Step 5: Pull and import each category in batches
        stats = {}
        for cat_key, pull_endpoint, _ in CATEGORIES:
            if (cat_key == "segments" and not use_segments) or (cat_key == "lyrics" and not self.lyrics):
                continue
            uuids_to_pull = needed.get(cat_key, [])
            if not uuids_to_pull:
                stats[cat_key] = 0
                continue

            imported = self._pull_and_import_category(
                cat_key, pull_endpoint, uuids_to_pull
            )
            stats[cat_key] = imported

        total = sum(stats.values())
        self._progress(f"Sync complete. Imported {total} items across {len(stats)} categories.")
        return stats

    def _ask(self, ask: Callable[[], Optional[dict]], key: str, what: str) -> Optional[dict]:
        """`ask()`'s answer when it holds `key`, asked at most twice: again
        after the wait a busy or rate-limited peer names (its Retry-After,
        120 s at most — retrying sooner lands inside the same window), else
        after 2 s. A refusal under load is a wait, and a failure is mostly
        transient — a TLS handshake interrupted, an HMAC timestamp drifting
        in a CPU stall, a keep-alive race —: neither ends the run's step.
        Every request a pull makes after its probe passes here, so the switch
        is read here: off, SharingOff ends the pull."""
        for attempt in (1, 2):
            if not self._sharing_enabled():
                raise SharingOff()
            answer = ask()
            if answer and key in answer:
                return answer
            if attempt == 1:
                wait = 2
                if answer and answer.get("retry_after"):
                    wait = min(int(answer["retry_after"]), 120)
                    logger.info(f"{what}: the peer is busy, re-asking in {wait}s")
                else:
                    logger.warning(f"{what} failed (attempt 1), retrying in {wait}s")
                time.sleep(wait)
        return None

    def _fetch_inventory(self, gaps: Gaps) -> Optional[dict]:
        """Inventory in ≤INVENTORY_CHUNK slices, merged: chunks are disjoint
        track sets, so list values concatenate."""
        n = math.ceil(gaps.total / INVENTORY_CHUNK)
        merged: dict = {k: [] for k in EMPTY_INVENTORY}
        for i, tracks in enumerate(_chunks(gaps.tracks(), INVENTORY_CHUNK), 1):
            t0 = time.monotonic()
            part = self._ask(lambda: self.api.sync_inventory(tracks), "tracks",
                             f"Inventory {i}/{n}")
            if part is None:
                return None
            asked = set(tracks)
            for k, v in part.items():
                if isinstance(v, list):
                    merged.setdefault(k, []).extend(_asked(v, asked))
            self._progress(
                f"  inventory {i}/{n}: {len(tracks)} tracks "
                f"in {time.monotonic() - t0:.1f}s")
        return merged

    def _holdings_inventory(self, health: dict, gaps: Gaps) -> Optional[dict]:
        """Inventory for our gaps by the cheaper direction: the peer's
        holdings filters (one download, cached by version, tested locally)
        when the ask is bigger than the filters, the exact inventory
        otherwise or when the peer has none. A track whose one want is its
        instruments (_lacking_only_instruments) is tested against the peer's
        instruments filter alone — the peer holding its segments says nothing
        of its instruments, and such a gap no peer can fill would otherwise
        be an inventory request every run; every other track against the
        tracks filter, as before: a peer that holds its segments or features
        is asked about it, and its instruments come in the same inventory —
        so a features record a newer methodology would replace keeps its
        track on the tracks filter. A peer that publishes no instruments
        filter holds no instruments this node can verify. An empty inventory
        when nothing is worth asking; None when a request failed."""
        if "holdings" not in self.peer_capabilities:
            self._progress(
                f"  peer has no holdings filter — asking about "
                f"{gaps.total} tracks directly")
            return self._fetch_inventory(gaps)

        key = holdings_key(self.api)
        cached = self.holdings_cache.get(key)
        summary = health.get("holdings")
        if not (isinstance(summary, dict)
                and all(_is_int(summary.get(k, 0)) for k in ("tracks", "instruments", "lyrics"))):
            summary = None
        fresh = cached and time.time() - cached["fetched_at"] < HOLDINGS_MAX_AGE_S
        if fresh or (cached and summary
                     and summary.get("version") == cached["version"]):
            filters = cached
        else:
            # Price the two directions: ~40 bytes per uuid on the wire
            # against ~1.2 bytes per held element in the filter.
            ask_cost = gaps.total * 40
            if summary:
                fetch_cost = (summary.get("tracks", 0) + summary.get("instruments", 0)
                              + summary.get("lyrics", 0)) * 1.2
                if fetch_cost > ask_cost:
                    self._progress(
                        f"  {gaps.total} track gaps weigh less than the "
                        f"peer's filter — asking directly")
                    return self._fetch_inventory(gaps)
            payload = self._ask(
                lambda: self.api.sync_holdings(cached["version"] if cached else None),
                "version", "Holdings")
            if payload is None:
                self._progress("  holdings request failed")
                return None
            if payload.get("unchanged") and cached:
                filters = cached
                filters["fetched_at"] = time.time()
            else:
                try:
                    filters = holdings_filters(payload)
                except ValueError as e:
                    self._progress(f"  holdings filter refused: {e}")
                    return None
                self.holdings_cache[key] = filters
                instruments, lyrics = filters["instruments"], filters["lyrics"]
                self._progress(
                    f"  holdings filter fetched: {filters['tracks'].n} tracks "
                    f"held by the peer"
                    + (f", {instruments.n} with instruments" if instruments else "")
                    + (f", {lyrics.n} with lyric vectors" if lyrics else ""))

        self.tested_version = filters["version"]
        only_instruments = self._lacking_only_instruments()
        held, instruments = filters["tracks"], filters.get("instruments")
        lyrics = filters.get("lyrics") if self.lyrics else None
        if lyrics is None:
            hits = [t for t in gaps.tracks()
                    if (instruments is not None and t in instruments
                        if t in only_instruments else t in held)]
        else:
            # A track lacking lyric vectors is a hit of the lyrics filter
            # too; one whose audio this node keeps whole at the newest
            # methodology (no pull replaces any of it) is tested against
            # that filter alone — a fully analysed owned track rides with
            # its artist, and asking a peer that holds its audio about it
            # would be an inventory request every run (LYRICS-VEC-1)
            kept, audio_kept = self._lyrics_kept(), self._audio_kept()
            hits = [t for t in gaps.tracks()
                    if (t not in kept and t in lyrics)
                    or (t not in audio_kept
                        and (instruments is not None and t in instruments
                             if t in only_instruments else t in held))]
        self._progress(
            f"  holdings filter: {len(hits)} of {gaps.said()} worth asking")
        if not hits:
            return dict(EMPTY_INVENTORY)
        return self._fetch_inventory(Gaps(hits))

    def _protected_analysis_tracks(self, uuids: list[str]) -> set:
        """Tracks whose local analysis a peer import must never replace: what
        this node holds (sync_queries.HELD_EMBEDDING) — first-hand (my own
        decode) or a sealed grid. Gap-fill only — densification / version
        upgrades of held grids are the deferred "deepen analysis" path."""
        conn = self._get_conn()
        with conn.cursor() as cur:
            cur.execute(
                f"""SELECT e.track_id::text FROM embeddings e
                    LEFT JOIN analysis_sources s ON s.id = e.analysis_source_id
                    WHERE e.track_id = ANY(%s::uuid[])
                      AND {sync_queries.HELD_EMBEDDING}""",
                [uuids],
            )
            return {row[0] for row in cur.fetchall()}

    def _local_segment_versions(self, candidates) -> dict[str, int]:
        """Of `candidates`, uuid -> local analysis_version for the tracks
        whose analysis this node holds (sync_queries.HELD_EMBEDDING). A mean
        without segments, or an imported grid a shed unsealed, is a gap:
        nothing seals it, so sealed segments are pulled to replace it."""
        candidates = list(candidates)
        if not candidates:
            return {}
        conn = self._get_conn()
        with conn.cursor() as cur:
            cur.execute(f"""SELECT e.track_id::text, MAX(e.analysis_version)
                              FROM embeddings e
                              LEFT JOIN analysis_sources s ON s.id = e.analysis_source_id
                             WHERE e.track_id = ANY(%s::uuid[])
                               AND {sync_queries.HELD_EMBEDDING}
                             GROUP BY e.track_id""", [candidates])
            return {row[0]: row[1] for row in cur.fetchall()}

    def _compute_needed(self, inventory: dict, use_segments: bool) -> dict:
        """Compare inventory with local data to find what's missing.

        Segments are planned from the `embeddings` inventory key, whose rows
        are [uuid, analysis_version, sealed segment count] — a row with no
        sealed segment offers nothing to pull — against the local rows this
        node holds (sync_queries.HELD_*: its own, or sealed); a held grid is
        never replaced (_protected_analysis_tracks). The features and the
        instruments, [uuid, analysis_version], against the records held: a
        held record is still pulled when the source's methodology is newer
        and the record is not this node's own — an imported record of a
        newer methodology replaces an imported one of an older, never a
        first-hand one (sync_queries.KEPT_RECORD, which the importers keep
        by), so nothing is pulled only to be dropped; and a methodology newer
        than this release computes is none at all (_NEWEST_ANALYSIS: the gate
        refuses it), nor a segment bundle this gate refused before, named by
        its seals' digest (_refused). Existence alone never delivers upgrades."""
        needed = {}
        checks = [("audio_features", "audio_features",
                   partial(self._held_records, "audio_features"), _NEWEST_ANALYSIS["features"]),
                  ("instruments", "instruments", partial(self._held_records, "track_instruments"),
                   _NEWEST_ANALYSIS["instruments"])]
        if use_segments:
            checks.insert(0, ("segments", "embeddings", self._local_segment_versions,
                              2 ** 15 - 1))
        for cat_key, inv_key, local_versions, newest in checks:
            t0 = time.monotonic()
            rows = inventory.get(inv_key) or []
            available_versions = {
                row[0]: row[1] for row in rows
                if isinstance(row, list) and len(row) >= 2 and _is_int(row[1])
                and 0 < row[1] <= newest
                and (cat_key != "segments" or (len(row) > 2 and row[2]))}
            if not available_versions:
                continue
            refused = (self._refused({row[0]: row[3] for row in rows
                                      if isinstance(row, list) and len(row) > 3
                                      and _is_uuid(row[0])})
                       if cat_key == "segments" else set())
            if refused:
                self._progress(f"  {cat_key}: {len(refused)} refused before — not pulled again")
                available_versions = {u: v for u, v in available_versions.items()
                                      if u not in refused}
                if not available_versions:
                    continue
            local = local_versions(available_versions)
            new = [u for u in available_versions if u not in local]
            if cat_key == "segments":
                outdated = [u for u, v in available_versions.items()
                            if u in local and local[u] < v]
            else:
                outdated = [u for u, v in available_versions.items()
                            if u in local and not local[u][1] and local[u][0] < v]
            candidates = new + outdated
            if cat_key == "segments" and candidates:
                protected = self._protected_analysis_tracks(candidates)
                if protected:
                    self._progress(
                        f"  segments: {len(protected)} protected "
                        f"(own analysis) — not pulled")
                    candidates = [u for u in candidates
                                  if u not in protected]
            if candidates:
                needed[cat_key] = candidates
                self._progress(
                    f"  {cat_key}: {len(new)} new + {len(outdated)} outdated "
                    f"/ {len(available_versions)} available"
                )
            self._note_slow(cat_key, t0)
        if self.lyrics:
            t0 = time.monotonic()
            lyrics = self._needed_lyrics(inventory.get("lyrics") or [])
            if lyrics:
                needed["lyrics"] = lyrics
                self._progress(f"  lyrics: {len(lyrics)} sets to take")
            self._note_slow("lyrics", t0)
        return needed

    def _held_lyrics(self, cur, tracks: list) -> dict:
        """Of `tracks`, uuid -> (first-hand, author, the unix time of its
        newest stamp) of the lyric set this node holds
        (sync_queries.HELD_LYRICS)."""
        cur.execute(f"""SELECT l.track_id::text, bool_or(NOT l.imported), max(l.author_pubkey),
                               max(extract(epoch FROM b.worker_date))::bigint
                          FROM lyrics_embeddings l
                          LEFT JOIN signing_batches b ON b.batch_root = l.batch_root
                         WHERE l.track_id = ANY(%s::uuid[]) AND {sync_queries.HELD_LYRICS}
                         GROUP BY l.track_id""", [tracks])
        return {r[0]: (r[1], r[2], r[3]) for r in cur.fetchall()}

    def _needed_lyrics(self, rows: list) -> list:
        """The tracks whose lyric set the inventory's [uuid, author, newest
        stamp, terms version, seals digest] rows offer and this node would
        keep (lyric_set_replaces), of a terms version no newer than its owner
        accepted — the gate refuses any other —, and not a set this node's
        gate refused before (_refused, by the row's digest: a peer older than
        the digest sends four fields, and its sets are planned as before)."""
        conn = self._get_conn()
        accepted = terms.accepted_version(conn) or 0
        offered = {row[0]: (row[1], row[2], row[4] if len(row) > 4 else None) for row in rows
                   if isinstance(row, list) and len(row) >= 4 and _is_uuid(row[0])
                   and _is_pubkey(row[1]) and _is_int(row[2]) and _is_int(row[3])
                   and 0 < row[3] <= accepted}
        refused = self._refused({t: digest for t, (_a, _at, digest) in offered.items()})
        if refused:
            self._progress(f"  lyrics: {len(refused)} refused before — not pulled again")
        offered = {t: o for t, o in offered.items() if t not in refused}
        if not offered:
            return []
        with conn.cursor() as cur:
            held = self._held_lyrics(cur, list(offered))
        return [t for t, (author, at, _digest) in offered.items()
                if lyric_set_replaces(held.get(t), author, at)]

    def _refused(self, offered: dict) -> set:
        """Of `offered` (track uuid -> the digest of the seals a peer's
        inventory names its segment bundle or lyric set by), the tracks whose
        record this node's gate refused under this revision (sync_refusals):
        what a pull would only drop. A track with no digest (a peer older
        than the digest) names no record, and is planned as before."""
        offered = {t: d for t, d in offered.items() if _is_digest(d)}
        if not offered:
            return set()
        conn = self._get_conn()
        with conn.cursor() as cur:
            cur.execute("""SELECT r.track_id::text
                             FROM unnest(%s::uuid[], %s::text[]) AS o(track_id, digest)
                             JOIN sync_refusals r ON r.track_id = o.track_id
                                                 AND r.seal_digest = o.digest
                            WHERE r.gate_rev = %s""",
                        (list(offered), list(offered.values()), GATE_REV))
            return {row[0] for row in cur.fetchall()}

    def _note_slow(self, cat_key: str, t0: float) -> None:
        """A local existence check is a handful of indexed lookups; when it
        takes seconds the node's database is the bottleneck (a sync went
        silent for six minutes here on 2026-09-06) — say so, with the time."""
        dt = time.monotonic() - t0
        if dt > 2.0:
            self._progress(f"  {cat_key}: local check took {dt:.1f}s")

    def _pull_and_import_category(
        self, cat_key: str, pull_endpoint: str, uuids: list[str]
    ) -> int:
        """Pull and import a single category in batches, each asked as
        `_ask` asks; a batch that fails twice logs a warning, and the
        broader incomplete-artist sync flow picks up the gap on the next
        pass."""
        total_imported = 0
        batch_size = (SEGMENT_PULL_BATCH if cat_key == "segments"
                      else self.batch_size)
        batches = [
            uuids[i: i + batch_size]
            for i in range(0, len(uuids), batch_size)
        ]

        for batch_idx, batch_uuids in enumerate(batches, 1):
            # Between two batches: a walk waits here while HQPlayer plays on
            # this machine (LISTEN-YIELD-1), its connection in no transaction —
            # the inventory's reads before the first batch end here. A peer's
            # push into this node (import_pushed) is serving and never waits
            if self._conn is not None and not self._conn.closed:
                self._conn.commit()
            self._hold()
            if load_meter.listening.closed:
                break                   # the process stops: no further batch
            self._progress(
                f"  {cat_key}: batch {batch_idx}/{len(batches)} "
                f"({len(batch_uuids)} items)..."
            )

            # a lyric pull carries the owner's terms statements (terms.HEADER)
            headers = self._terms_headers() if cat_key == "lyrics" else None
            result = self._take_page(
                lambda: self.api.sync_pull(pull_endpoint, batch_uuids, headers),
                f"Pull {cat_key} batch {batch_idx}")
            if result is None:
                logger.warning(
                    f"Pull {cat_key} batch {batch_idx} failed after retry, "
                    f"skipping {len(batch_uuids)} uuids"
                )
                continue

            result = answer_to(result, set(batch_uuids))
            if not result["items"]:
                continue

            imported = self._import_items(cat_key, result)
            total_imported += imported
            # What a pull that sharing turned off ends still counts (run_sync).
            self._pulled[cat_key] = total_imported

        return total_imported

    def _take_page(self, pull: Callable[[], Optional[dict]], what: str) -> Optional[dict]:
        """One page of a pull (_ask) on the run's account: not asked for once
        the account is closed, and counted by what was unpacked of it, read
        whole or not."""
        if self._taking is None:
            return self._ask(pull, "items", what)
        peer = holdings_key(self.api)[0] or self.api.base_url
        why = self._taking.closed(peer)
        if why:
            raise intake.Closed(why)
        before = self.api.unpacked
        try:
            return self._ask(pull, "items", what)
        finally:
            self._taking.took(peer, self.api.unpacked - before)

    def _terms_headers(self) -> dict:
        """The terms header this node's pull of lyric vectors carries: each
        version its owner accepted, signed by its key; none without a key."""
        peer = getattr(self.api, "peer", None)
        value = (terms.header_value(peer.sign, terms.accepted(self._get_conn()))
                 if peer is not None else None)
        return {terms.HEADER: value} if value else {}

    def _import_items(self, category: str, result: dict) -> int:
        """Import a pull response into the local database — a category of
        _IMPORTERS only, whatever a payload names itself (a pull, a push,
        a share file).

        Records that land are said to the pages with the commit that makes
        them visible (NOTIFY sautium_library, once a batch): they change the
        Library's coverage and what the guidance trail asks to analyse,
        whoever started the exchange and whichever process imports — the
        launcher's, the backend's, a CLI. A walk's run says its end as well
        (sync_walk.write_sync_status); until 2026-11-24 that was the only
        word, and a peer's push or a share file's import said nothing."""
        importer = self._IMPORTERS.get(category)
        if importer is None:
            logger.warning(f"No importer for category: {category}")
            return 0
        importer = importer.__get__(self)

        batches = result.get("batches")
        batches = batches if isinstance(batches, dict) else {}
        items = [it for it in result["items"] if wire.storable(it)]
        if len(items) < len(result["items"]):
            logger.warning("sync import: dropped %d %s record(s) the database does not hold%s",
                           len(result["items"]) - len(items), category, self._served_by())

        authors: set = set()          # of the records whose seal verified
        conn = self._get_conn()
        try:
            # Sealed categories also need the response-level Worker-timestamp
            # map to verify (and re-serve) the full chain.
            if category in ("segments", "audio_features", "instruments", "lyrics"):
                count = importer(conn, items, batches, authors)
            else:
                # Sealed plain rows verify here rather than inside the
                # importer: one gate, and no way to add a category that
                # quietly skips it.
                kind = _ENRICHMENT_KIND_BY_CATEGORY.get(category)
                if kind:
                    items = self._verify_enrichment(kind, items, batches)
                    if not items:
                        return 0
                    authors.update(*(seal_authors(it) for it in items))
                    self._insert_batches_for(conn, batches, items)
                count = importer(conn, items)
            if count:
                with conn.cursor() as cur:
                    cur.execute("NOTIFY sautium_library")
            conn.commit()
        except Exception as e:
            conn.rollback()
            logger.error(f"Import {category} failed: {e}")
            # Support diagnostics: a category that never lands is invisible in
            # the run's totals ("0 items" reads as "nothing new"), so the
            # failure is recorded here, where it is caught.
            from desktop.config_manager import get_data_dir
            from desktop.p2p import diag_events
            diag_events.record_or_spool(
                self.db_dsn, get_data_dir(), "sync.import_failed",
                {"category": category, "error": str(e)[:500]})
            return 0
        self._note_carried(result.get("authors"), authors)
        return count

    def _served_by(self) -> str:
        """Who served what an import drops, for its warning: the peer's node
        id (the key its TLS channel pinned, or a push's deliverer), never its
        address — a holder serving a record wrong is found by it (B-463: the
        same lyric sets dropped at every sync for a day, the line naming no
        holder). A share file names none."""
        via = (self._delivered_by[0] if self._delivered_by is not None
               else getattr(self.api, "peer_pubkey", None))
        return f" (served by node {via[:16]}…)" if isinstance(via, str) and via else ""

    # -- Witnessing the authors a payload carried (BIRTH-SYNC slice 2) -------

    def _deliverer(self) -> Optional[tuple]:
        """(the deliverer's key, the `carried` sink), or None when nobody
        delivered the payload: a share file, an unsigned push."""
        if self._delivered_by is not None:
            return self._delivered_by
        sink = getattr(getattr(self.api, "peer", None), "carried", None)
        via = getattr(self.api, "peer_pubkey", None)
        return (via.lower(), sink) if sink is not None and via else None

    def _note_carried(self, entries, authors: set) -> None:
        """The certificate the payload's `authors` map carried for each author
        of a record whose seal verified goes on this node's witness record as
        a `carried` sighting delivered by the peer. The record's own check
        decides, as on every channel (desktop/p2p/witness.py): a certificate
        valid for that author, no proof read. The deliverer is no carried
        author — it introduced itself, or this node dialed it — and a payload
        nobody delivered is no sighting at all. The sink never raises."""
        delivered = self._deliverer()
        if delivered is None or not isinstance(entries, dict):
            return
        via, sink = delivered
        by_key = {k.lower(): v for k, v in entries.items() if isinstance(k, str)}
        for author in sorted(authors - {via}):
            entry = by_key.get(author)
            cert = entry.get("author_cert") if isinstance(entry, dict) else None
            if isinstance(cert, dict):
                sink(cert, author, via)

    # -- Seal verification (verify-on-import) -------------------------------

    # Which wire field names the entity a record hangs off.
    _ENRICHMENT_ENTITY = {"track_mbid": "track_uuid"}
    # The field a kind's current record format added, and that format's
    # version: an item without it is of the format before, sealed over bytes
    # this release no longer rebuilds (track_mbid v3, 2026-11-19: the
    # matcher's version inside the signed bytes).
    _ENRICHMENT_FORMAT = {"track_mbid": ("matcher_version", rs.TRACK_MBID_RECORD_VERSION)}

    def _verify_enrichment(self, kind: str, items: list, batches: dict) -> list:
        """Keep only the records whose seal checks out.

        Unsigned records used to be accepted here on the grounds that a peer
        which has not signed yet is not a liar. That was wrong at the network
        level rather than the peer level: an unsigned record is one nobody can
        be held to, and this node would go on to REDISTRIBUTE it — so an
        unattributable claim would spread with our address on it. Enrichment
        the network carries has to be attributable end to end, which means a
        record with no seal is a record we do not take. Nodes sign their own
        material on the next sign_audio run, so this costs a peer nothing but
        a delay.

        A signature that does not check out was always dropped and still is:
        corrupt or forged, and there is no version of "accept it anyway" that
        leaves the seal meaning anything.

        A record of the format before its kind's current one is dropped too,
        and said apart (B-268): no verifier of this release reads its seal,
        so its failing is no evidence against it — a peer of 0.2.0 or older,
        or a share file it exported, serves genuine track_mbid v2 records
        (the seed's own skips its stale categories before the gate,
        seed_import). Stripping the field gains a forger nothing: the record
        is dropped either way, said at debug."""
        batch_ok = self._batch_verifier(batches)
        key = self._ENRICHMENT_ENTITY[kind]
        added, current = self._ENRICHMENT_FORMAT.get(kind, (None, None))
        kept, dropped, unsigned, older, malformed = [], 0, 0, 0, []
        for it in items:
            if added is not None and added not in it:
                older += 1
                continue
            if not it.get("signature"):
                unsigned += 1
                continue
            why = _binding_malformed(it)
            if why:
                malformed.append(why)
                continue
            try:
                content = rs.blake2b_hex(rs.canonical_enrichment_blob(kind, it))
                payload = rs.enrichment_payload(
                    it.get("author_pubkey") or "", kind, it.get(key) or "",
                    it.get("source") or "", content, it.get("fetched_at"))
            except (KeyError, ValueError, TypeError, AttributeError):
                payload = None
            if not (payload
                    and _sealed(payload, it["signature"], it.get("author_pubkey"),
                                it.get("merkle_proof"), it.get("batch_root"), batch_ok)):
                dropped += 1
                continue
            kept.append(it)
        if older:
            logger.debug("sync import: refused %d %s record(s) of the format before v%d "
                         "(no %s) — this release has no verifier for it",
                         older, kind, current, added)
        if malformed:
            logger.warning("sync import: dropped %d %s record(s) not written as one (%s)%s",
                           len(malformed), kind, malformed[0], self._served_by())
        if dropped:
            logger.warning("sync import: dropped %d %s record(s) — seal invalid%s",
                           dropped, kind, self._served_by())
        if unsigned:
            logger.warning("sync import: dropped %d unsigned %s record(s) — "
                           "the peer has not signed this material yet%s",
                           unsigned, kind, self._served_by())
        return kept

    def _insert_batches_for(self, conn, batches: dict, items: list) -> None:
        """Store the Worker timestamps the surviving seals reference, so this
        node can re-serve the whole chain instead of relaying orphaned seals."""
        roots = {i["batch_root"] for i in items if i.get("batch_root")}
        if not roots:
            return
        with conn.cursor() as cur:
            self._insert_batches(cur, batches, roots)

    @staticmethod
    def _seal_values(item: dict) -> tuple:
        """The five seal columns in a fixed order, for the INSERT templates."""
        return (item.get("fetched_at"), item.get("author_pubkey"),
                item.get("signature"), item.get("batch_root"),
                psycopg2.extras.Json(item.get("merkle_proof"))
                if item.get("merkle_proof") is not None else None)

    @staticmethod
    def _batch_verifier(batches: dict):
        """Per-import cache: batch_root -> Worker-timestamp chain verdict
        (authority trusted + countersignature over {root, date, ip_hash}, and
        the submitter's key, which that signature does not cover, a key)."""
        cache: dict = {}

        def ok(root) -> bool:
            if not root:
                return False
            if root not in cache:
                b = batches.get(root)
                try:
                    cache[root] = bool(
                        isinstance(b, dict) and b.get("authority") in TRUSTED_AUTHORITIES
                        and _signed_as_written(b.get("author_pubkey"), b.get("worker_sig"))
                        and rs.verify_timestamp(
                            root, b["worker_date"], b["ip_hash"],
                            b["worker_sig"], b["authority"],
                            int(b.get("timestamp_version") or rs.TIMESTAMP_VERSION)))
                except (KeyError, TypeError, ValueError, AttributeError):
                    cache[root] = False     # a malformed entry is no valid batch
            return cache[root]

        return ok

    @staticmethod
    def _insert_batches(cur, batches: dict, roots: set):
        """Store the Worker-timestamp rows referenced by verified seals, so
        this node re-serves the full chain (relay keeps authorship intact).
        A peer on the wire format before timestamp_version sends none — its
        batches are the one format that ever existed."""
        if not roots:
            return
        psycopg2.extras.execute_values(
            cur,
            """INSERT INTO signing_batches
               (batch_root, author_pubkey, worker_date, ip_hash,
                worker_sig, authority, timestamp_version)
               VALUES %s ON CONFLICT (batch_root) DO NOTHING""",
            [(r, batches[r]["author_pubkey"], batches[r]["worker_date"],
              batches[r]["ip_hash"], batches[r]["worker_sig"],
              batches[r]["authority"],
              int(batches[r].get("timestamp_version") or rs.TIMESTAMP_VERSION))
             for r in roots],
            template="(%s, %s, %s::timestamptz, %s::uuid, %s, %s, %s)",
        )

    @staticmethod
    def _portrait(vectors: list) -> list:
        """normalize(mean(segment vectors)) — the local mean derivation,
        mirroring backend/embeddings.py _compute_segments. The mean is a
        derived aggregate, never wire data (see desktop/p2p/record_sig.py)."""
        dim = len(vectors[0])
        n = len(vectors)
        mean = [sum(v[i] for v in vectors) / n for i in range(dim)]
        norm = math.sqrt(sum(x * x for x in mean)) or 1.0
        return [x / norm for x in mean]

    @staticmethod
    def _vec_text(values: list) -> str:
        """pgvector text literal; repr keeps the shortest float round-trip."""
        return "[" + ",".join(repr(float(x)) for x in values) + "]"

    # -- Category importers (batch) ----------------------------------------

    def _import_segments(self, conn, items: list[dict], batches: dict, authors: set) -> int:
        """Import per-track segment bundles: verify every seal, store the
        segments seal-intact, derive the track mean locally. A bundle with ANY
        invalid OR MISSING seal is dropped whole — a broken seal on
        TLS-protected wire is evidence of tampering, and an unsigned one is a
        claim this node would go on to redistribute unattributably. A bundle of
        any model but the one a segment is of (record_sig.SEGMENT_MODEL_UUID)
        is refused, its seals remembered (since 2026-12-21, SYNC-SEAL-2,
        B-467): a grid in another space compares with none of this model's,
        and a node holding one beside its own served both as one bundle. Returns
        the count of imported tracks; `authors` gains the author of every
        bundle whose seals all verified under one key."""
        batch_ok = self._batch_verifier(batches)
        refused = []

        def refuse(item, why, of_its_seals=False):
            """Dropped, logged; remembered (_remember_refusals) only when
            `of_its_seals`: the rule read what the seals cover alone."""
            logger.warning("sync import: dropping track %s — %s%s",
                           str(item.get("track_uuid", "?"))[:8], why, self._served_by())
            if of_its_seals:
                refused.append((item, why))

        # Decode + verify outside the write path: (item, [(idx, floats, seal)])
        decoded = []
        for item in items:
            why = _well_formed(item, "segments")
            if why:
                refuse(item, why)
                continue
            prov = item["provenance"]
            if not _on_the_grid(item.get("segments"), prov["duration_seconds"]):
                refuse(item, "segments off the grid", of_its_seals=True)
                continue
            # Before the name, which no seal covers: a bundle of another
            # model is its author's whatever name rides with it
            if item["model_uuid"].lower() != rs.SEGMENT_MODEL_UUID:
                refuse(item, "a model this release does not compute", of_its_seals=True)
                continue
            if not _names_its_model(item):
                refuse(item, "its model id is not its model name's")
                continue
            segs, bad, of_its_seals = [], None, False
            for s in item.get("segments", []):
                try:
                    raw = base64.b64decode(s["v"], validate=True)
                    floats = rs.vector_from_bytes(raw)
                except (KeyError, ValueError, TypeError, struct.error):
                    bad = f"segment {s.get('i')} undecodable"
                    break
                if len(floats) != VECTOR_DIM:
                    bad, of_its_seals = f"segment {s.get('i')} of {len(floats)} dimensions", True
                    break
                if not is_unit(floats):
                    bad, of_its_seals = f"segment {s.get('i')} not a unit vector", True
                    break
                if not s.get("signature"):
                    bad = f"segment {s.get('i')} unsigned"
                    break
                try:
                    payload = rs.segment_payload(
                        s.get("author_pubkey") or "", item["track_uuid"],
                        prov["chromaprint"], prov["duration_seconds"],
                        item["model_uuid"], s["i"], rs.vector_hash(raw),
                        grid_version=prov["grid_version"])
                except (ValueError, TypeError, AttributeError):
                    payload = None
                if not (payload
                        and _sealed(payload, s.get("signature"), s.get("author_pubkey"),
                                    s.get("proof"), s.get("batch_root"), batch_ok)):
                    bad = f"segment {s['i']} seal invalid"
                    break
                seal = (s["author_pubkey"], s["signature"], s["batch_root"],
                        psycopg2.extras.Json(s["proof"]))
                segs.append((s["i"], floats, seal))
            if bad:
                refuse(item, bad, of_its_seals)
            elif segs:
                decoded.append((item, segs))
                # An honest bundle is one author's analysis, sealed by one
                # key; one that mixes keys imports all the same, but credits
                # no author: one bundle must not carry a certificate per key.
                sealed_by = {seal[0].lower() for _i, _f, seal in segs}
                if len(sealed_by) == 1:
                    authors.update(sealed_by)

        self._remember_refusals(conn, refused, lambda it: _authored_digest(it, batch_ok))
        if not decoded:
            return 0

        with conn.cursor() as cur:
            # Batch upsert embedding models (deduplicated)
            models_seen = {}
            for item, segs in decoded:
                mid = item.get("model_uuid")
                if mid and mid not in models_seen:
                    models_seen[mid] = (mid, item.get("model_name", "unknown"),
                                        len(segs[0][1]))
            if models_seen:
                psycopg2.extras.execute_values(
                    cur,
                    """INSERT INTO embedding_models (id, name, dimension)
                       VALUES %s ON CONFLICT (id) DO NOTHING""",
                    list(models_seen.values()),
                    template="(%s, %s, %s)",
                )

            # Import-side guard (the planner prefilters, the importer
            # enforces): never replace what this node holds — first-hand
            # analysis or a sealed grid. Dropped first, so provenance is
            # registered only for what is kept: a dropped item leaves no
            # imported row that nothing links to.
            kept = self._drop_protected(
                cur, [item for item, _ in decoded],
                f"""SELECT e.track_id::text FROM embeddings e
                    LEFT JOIN analysis_sources s ON s.id = e.analysis_source_id
                    WHERE e.track_id = ANY(%s::uuid[])
                      AND {sync_queries.HELD_EMBEDDING}""",
                "segments")
            kept_uuids = {i["track_uuid"] for i in kept}
            if not kept_uuids:
                return 0
            source_map = self._upsert_analysis_sources(cur, kept)

            self._insert_batches(cur, batches, {
                seal[2]
                for item, segs in decoded if item["track_uuid"] in kept_uuids
                for _, _, seal in segs if seal})

            # one bundle per track, the first: a track's grid is one author's
            bundles: dict = {}
            for item, segs in decoded:
                if item["track_uuid"] in kept_uuids:
                    bundles.setdefault(item["track_uuid"], (item, segs))
            writing = [item for item, _segs in bundles.values()]

            def one(item):
                self._write_bundle(cur, item, bundles[item["track_uuid"]][1], source_map)

            def page():
                for item in writing:
                    one(item)
            return _page_write(cur, "track", writing, page, one)

    def _write_bundle(self, cur, item: dict, segs: list, source_map: dict) -> None:
        """One bundle's mean and segments, replacing the track's grid."""
        mean = self._portrait([floats for _, floats, _ in segs])
        cur.execute(
            """INSERT INTO embeddings
               (track_id, model_id, vector, analysis_source_id,
                analysis_version)
               VALUES (%s, %s, %s::vector, %s, %s)
               ON CONFLICT (track_id, model_id) DO UPDATE SET
                   vector = EXCLUDED.vector,
                   analysis_source_id = EXCLUDED.analysis_source_id,
                   analysis_version = EXCLUDED.analysis_version,
                   updated_at = CURRENT_TIMESTAMP
               RETURNING id""",
            (item["track_uuid"], item["model_uuid"],
             self._vec_text(mean), self._source_id(source_map, item),
             item.get("analysis_version", 1)))
        emb_id = cur.fetchone()[0]
        # An author's grid of another model, taken before the gate refused
        # them, goes as this one lands (SYNC-SEAL-2, 2026-12-21): it is held
        # by nobody (sync_queries.HELD_EMBEDDING), and a second grid beside
        # this one breaks the readers of "the track's grid" (search.py's
        # target). This node's own grid of any model is never touched; the
        # analysis pass keeps the same rule (embeddings._persist_analysis).
        # Its source row stays, linked to nothing: it goes with the track,
        # and material.root_among takes it as any other row.
        cur.execute(
            """DELETE FROM embeddings e USING analysis_sources s
                WHERE e.track_id = %s AND e.model_id <> %s::uuid
                  AND s.id = e.analysis_source_id AND s.imported""",
            (item["track_uuid"], item["model_uuid"]))
        # The grid is atomic — an upgraded imported-mean row never
        # mixes leftover segments from another pull.
        cur.execute(
            "DELETE FROM embedding_segments WHERE embedding_id = %s",
            (emb_id,))
        psycopg2.extras.execute_values(
            cur,
            """INSERT INTO embedding_segments
               (embedding_id, segment_index, vector,
                author_pubkey, signature, batch_root, merkle_proof)
               VALUES %s""",
            [(emb_id, idx, self._vec_text(floats),
              *(seal or (None, None, None, None)))
             for idx, floats, seal in segs],
            template="(%s, %s, %s::vector, %s, %s, %s, %s)",
            page_size=200,
        )

    @staticmethod
    def _upsert_analysis_sources(cur, items: list[dict]) -> dict:
        """Upsert the distinct provenance rows carried by analysis items and
        return {(track_uuid, chromaprint, duration): analysis_sources.id}. media_file_id
        is always NULL and imported=true — the sender's material is not ours,
        so these sources are never signable here (sign_audio excludes
        imported).

        Each item is linked to the IMPORTED row of its own declaration only —
        the print and the duration its seal binds: its own twin when this
        node registered the declaration first-hand too (an author's records
        under this node's own row would read as this node's, and be signed
        by it after the next shed of their seals), and a row of its own when
        another author declared another duration of the print (its records,
        under that row, would no longer verify). A row new here joins its
        track's material group (material.root_among: an equal print within
        the duration bound with no comparison, else the first row the rule
        matches); one seen before is never compared again.

        `provider_id` stays NULL for imported rows, and honestly so: the wire
        does not say whether the author analysed a file or a stream (see
        _provenance_item), and the column exists only to rank OUR OWN
        analysis. Every item here passed its seal check, so the fingerprint
        is in the alphabet the row key's decode() expects."""
        prov = {}
        for item in items:
            p = item["provenance"]
            prov[(item["track_uuid"], p["chromaprint"], p["duration_seconds"])] = p
        if not prov:
            return {}
        values = [
            (tid, fp, duration, p["grid_version"], p["is_lossless"])
            for (tid, fp, duration), p in prov.items()
        ]
        rows = psycopg2.extras.execute_values(
            cur,
            """INSERT INTO analysis_sources
               (track_id, chromaprint, duration_seconds,
                grid_version, is_lossless, imported)
               VALUES %s
               ON CONFLICT (track_id, chromaprint_key, duration_seconds, imported, copy_rank)
                   -- a write to no key column: the row lock it takes does not
                   -- wait on a registration's hold of the row as a root
                   DO UPDATE SET grid_version = analysis_sources.grid_version
               RETURNING id, track_id::text, chromaprint, duration_seconds, xmax = 0""",
            values,
            template="(%s::uuid, %s, %s, %s, %s, true)",
            fetch=True,
        )
        SyncClient._join_groups(cur, sorted((r[0], r[1]) for r in rows if r[4]))
        return {(r[1], r[2], r[3]): r[0] for r in rows}

    @staticmethod
    def _join_groups(cur, new_rows: list) -> None:
        """Put each new row — (id, track uuid), in id order — in its track's
        material group."""
        if not new_rows:
            return
        cur.execute("""SELECT id, track_id::text, material_of, chromaprint, duration_seconds
                         FROM analysis_sources WHERE track_id = ANY(%s::uuid[])
                        ORDER BY id""", [sorted({t for _i, t in new_rows})])
        by_track: dict = {}
        for r in cur.fetchall():
            by_track.setdefault(r[1], []).append([r[0], r[2], r[3], r[4]])
        new_ids = {sid for sid, _t in new_rows}
        joined = []
        for sid, track in new_rows:
            rows = by_track[track]
            me = next(r for r in rows if r[0] == sid)
            # among the rows before it: those here already, and the new
            # ones that joined before it
            root = material.root_among(me[2], me[3], [r for r in rows if r is not me and (
                r[0] not in new_ids or r[0] < sid)])
            if root is not None:
                me[1] = root
                joined.append((sid, root))
        if joined:
            # held while the rows join them: a root a merge deleted meanwhile
            # leaves its joiner a root of its own, one it re-rooted hands
            # over its new root
            cur.execute("SELECT id, material_of FROM analysis_sources WHERE id = ANY(%s) "
                        "FOR KEY SHARE", [sorted({r for _s, r in joined})])
            held = dict(cur.fetchall())
            joined = [(sid, held[root] or root) for sid, root in joined if root in held]
        if joined:
            psycopg2.extras.execute_values(
                cur, """UPDATE analysis_sources s SET material_of = v.root
                          FROM (VALUES %s) AS v(id, root) WHERE s.id = v.id""",
                joined, template="(%s, %s)")

    @staticmethod
    def _drop_protected(cur, items: list[dict], protected_sql: str,
                        what: str) -> list[dict]:
        """Filter out items whose EXISTING local row must not be replaced by
        an unsigned import. Tier-0 lite: my own complete/signed analysis
        always outranks a peer's copy of anything."""
        if not items:
            return items
        cur.execute(protected_sql, ([i["track_uuid"] for i in items],))
        protected = {r[0] for r in cur.fetchall()}
        if protected:
            logger.debug("sync import: %d %s rows protected (own analysis)",
                         len(protected), what)
        return [i for i in items if i["track_uuid"] not in protected]

    @staticmethod
    def _source_id(source_map: dict, item: dict) -> int:
        p = item["provenance"]
        return source_map[(item["track_uuid"], p["chromaprint"], p["duration_seconds"])]

    @staticmethod
    def _drop_kept(cur, items: list[dict], table: str, what: str) -> list[dict]:
        """Filter out the items — one per track — whose track's record of
        `table` this node keeps against them (sync_queries.KEPT_RECORD): its
        own first-hand record, or a sealed one of a methodology no older than
        the item's — an imported record of an older methodology is replaced
        by a newer one, as the planner asked for it."""
        if not items:
            return items
        cur.execute(f"""SELECT i.track_id::text
                          FROM unnest(%s::uuid[], %s::int[]) AS i(track_id, version)
                          JOIN {table} a ON a.track_id = i.track_id
                          LEFT JOIN analysis_sources s ON s.id = a.analysis_source_id
                         WHERE {sync_queries.KEPT_RECORD.format(v="i.version")}""",
                    ([i["track_uuid"] for i in items],
                     [i.get("analysis_version", 1) for i in items]))
        kept = {r[0] for r in cur.fetchall()}
        if kept:
            logger.debug("sync import: %d %s items kept out (own or no older)", len(kept), what)
        return [i for i in items if i["track_uuid"] not in kept]

    @staticmethod
    def _remember_refusals(conn, refused: list,
                           authored_digest: Callable[[dict], Optional[str]]) -> None:
        """The segment bundles and lyric sets the gate refused on what their
        seals cover alone, of their author's own, remembered against the
        record itself — its track, the digest of the very seals checked
        (`authored_digest`: _authored_digest, _lyric_set_authored_digest) and
        this gate's revision — so no walk asks any peer for it again until one
        of them changes; written in the import's transaction. Nothing else is
        remembered: a record whose seals do not check out (one a peer altered
        under the real record's seals, or served wrong — B-463's -0 values,
        whose seals never changed when the serve path was fixed) or refused on
        a field no seal covers is asked for again of whoever offers it, nor a
        track the canon merged meanwhile (its row is taken FOR KEY SHARE)."""
        rows = {}
        for item, why in refused:
            track = item.get("track_uuid")
            digest = authored_digest(item) if _is_uuid(track) else None
            if digest:
                rows[(track, digest)] = why
        if not rows:
            return
        with conn.cursor() as cur:
            cur.execute("""INSERT INTO sync_refusals (track_id, seal_digest, gate_rev, reason)
                           SELECT r.track_id, r.digest, %s, r.why
                             FROM unnest(%s::uuid[], %s::text[], %s::text[]) AS r(track_id, digest, why)
                            WHERE r.track_id IN (SELECT id FROM tracks WHERE id = ANY(%s::uuid[])
                                                    FOR KEY SHARE)
                           ON CONFLICT (track_id, seal_digest) DO UPDATE
                              SET gate_rev = EXCLUDED.gate_rev, reason = EXCLUDED.reason,
                                  refused_at = now()""",
                        (GATE_REV, [t for t, _d in rows], [d for _t, d in rows],
                         list(rows.values()), [t for t, _d in rows]))

    def _import_audio_features(self, conn, items: list[dict],
                               batches: dict, authors: set) -> int:
        return self._import_records(conn, items, batches, authors, "features")

    def _import_instruments(self, conn, items: list[dict],
                            batches: dict, authors: set) -> int:
        return self._import_records(conn, items, batches, authors, "instruments")

    def _import_records(self, conn, items: list[dict], batches: dict, authors: set,
                        kind: str) -> int:
        """Import the per-track records of `kind` (_RECORD_KINDS: features,
        instruments) whose seal verifies; `authors` gains the author of
        each."""
        table, fields, digest, payload_of = _RECORD_KINDS[kind]
        batch_ok = self._batch_verifier(batches)

        # Verify-on-import: a row must verify end-to-end (author sig → Merkle
        # proof → Worker timestamp over the transmitted values) or it drops.
        # Unsigned rows drop too — see _verify_enrichment for why: we would
        # redistribute them, and an unattributable claim must not travel with
        # our address on it. A record of an older format of its kind (a v3
        # features record) is rebuilt in this one and fails here.
        verified = []
        for item in items:
            if not item.get("signature"):
                logger.warning(
                    "sync import: dropping unsigned %s %s%s", kind,
                    item.get("track_uuid", "?")[:8], self._served_by())
                continue
            why = _well_formed(item, kind)
            if why:
                logger.warning("sync import: dropping %s %s — %s%s",
                               kind, str(item.get("track_uuid", "?"))[:8], why, self._served_by())
                continue
            prov = item["provenance"]
            try:
                payload = payload_of(
                    item.get("author_pubkey") or "", item["track_uuid"],
                    prov["chromaprint"], prov["duration_seconds"],
                    item.get("analysis_version", 1), rs.blake2b_hex(digest(item)))
            except (KeyError, ValueError, TypeError, AttributeError):
                payload = None
            if not (payload
                    and _sealed(payload, item["signature"], item.get("author_pubkey"),
                                item.get("merkle_proof"), item.get("batch_root"), batch_ok)):
                logger.warning(
                    "sync import: dropping %s %s — seal invalid%s", kind,
                    item.get("track_uuid", "?")[:8], self._served_by())
                continue
            verified.append(item)
            authors.add(item["author_pubkey"].lower())
        # One record per track: of a track named twice, its newest
        # methodology (the first of equals), as a later pull of it would land.
        newest: dict = {}
        for item in verified:
            held = newest.get(item["track_uuid"])
            if held is None or item.get("analysis_version", 1) > held.get("analysis_version", 1):
                newest[item["track_uuid"]] = item
        items = list(newest.values())
        if not items:
            return 0

        with conn.cursor() as cur:
            # The data write never replaces what this node keeps: its own
            # first-hand analysis — file or stream, the line the segments
            # importer draws — or a SEALED row of a methodology no older
            # (overwriting would strip its seal via the guard trigger).
            # Provenance registers for the kept items only.
            items = self._drop_kept(cur, items, table, kind)
            if not items:
                return 0
            source_map = self._upsert_analysis_sources(cur, items)
            self._insert_batches(
                cur, batches,
                {i["batch_root"] for i in items if i.get("signature")})
            columns = list(fields) + ["analysis_source_id", "analysis_version",
                                      "author_pubkey", "signature", "batch_root", "merkle_proof"]
            # Asked again at the write: a record this node made since
            # _drop_kept read the row stands (an unseen source is a new one)
            upsert = f"""INSERT INTO {table} AS a (track_id, {", ".join(columns)})
                   VALUES %s
                   ON CONFLICT (track_id) DO UPDATE SET
                       {", ".join(f"{c} = EXCLUDED.{c}" for c in columns)},
                       updated_at = CURRENT_TIMESTAMP
                   WHERE a.analysis_source_id IS NULL
                      OR EXISTS (SELECT 1 FROM analysis_sources s
                                  WHERE s.id = a.analysis_source_id AND s.imported)"""
            template = "(" + ", ".join(["%s"] * (len(columns) + 1)) + ")"
            values = {
                item["track_uuid"]: (
                    item["track_uuid"],
                    *(psycopg2.extras.Json(item[f]) if of == _SCORES else item.get(f)
                      for f, of in fields.items()),
                    self._source_id(source_map, item), item.get("analysis_version", 1),
                    item["author_pubkey"], item["signature"], item["batch_root"],
                    psycopg2.extras.Json(item["merkle_proof"]))
                for item in items
            }
            return _page_write(
                cur, kind, items,
                lambda: psycopg2.extras.execute_values(cur, upsert, list(values.values()),
                                                       template=template, page_size=500),
                lambda item: psycopg2.extras.execute_values(cur, upsert, [values[item["track_uuid"]]],
                                                            template=template))

    def _import_track_mbids(self, conn, items: list[dict]) -> int:
        """Sealed track↔recording bindings: the track must exist, and an
        existing binding outranks a restatement — but for an imported one of
        an older matcher, which a newer one replaces (KEPT_RECORD's rule for
        the analysis records); this node's own is never replaced. A binding of
        a methodology this release does not compute is refused: its seal
        would replace every imported binding of the recording for good.
        Returns the bindings written: one its recording's binding here kept
        out is no import (until 2026-12-19 the count was what was handed, and
        "Carrying 86 track_mbids record(s)" was logged every walk for
        bindings that never landed, B-487)."""
        made = [i for i in items if _is_int(i.get("matcher_version"))
                and 1 <= i["matcher_version"] <= rs.MATCHER_VERSION]
        if len(made) < len(items):
            logger.warning("track_mbids: %d binding(s) refused — a matcher version that is not one, "
                           "or one this release does not compute (above %d)",
                           len(items) - len(made), rs.MATCHER_VERSION)
        # one row per recording: a page that names it twice would have the
        # upsert reach its row twice, which PostgreSQL refuses for the page
        items = list({i["recording_mbid"]: i for i in sorted(made, key=lambda i: i["matcher_version"])}.values())
        if not items:
            return 0
        uuids = list({item["track_uuid"] for item in items})
        with conn.cursor() as cur:
            cur.execute("SELECT id::text FROM tracks WHERE id = ANY(%s::uuid[])",
                        (uuids,))
            known = {r[0] for r in cur.fetchall()}
            items = [item for item in items if item["track_uuid"] in known]
            if not items:
                return 0
            written = 0

            def write(rows: list) -> None:
                nonlocal written
                written += len(psycopg2.extras.execute_values(cur, upsert, [
                    (item["recording_mbid"], item["track_uuid"],
                     item.get("confidence"), item["matcher_version"], item["fetched_at"],
                     *self._seal_values(item)[1:])
                    for item in rows],
                    template="(%s::uuid, %s::uuid, %s::mb_match_confidence, %s::smallint,"
                             " %s::timestamptz, %s, %s, %s, %s, TRUE)",
                    page_size=len(rows), fetch=True))

            upsert = """INSERT INTO track_mbids
                       (recording_mbid, track_id, confidence, matcher_version, created_at,
                        author_pubkey, signature, batch_root, merkle_proof,
                        imported)
                   VALUES %s
                   ON CONFLICT (recording_mbid) DO UPDATE SET
                       track_id = EXCLUDED.track_id, confidence = EXCLUDED.confidence,
                       matcher_version = EXCLUDED.matcher_version, created_at = EXCLUDED.created_at,
                       author_pubkey = EXCLUDED.author_pubkey, signature = EXCLUDED.signature,
                       batch_root = EXCLUDED.batch_root, merkle_proof = EXCLUDED.merkle_proof
                   WHERE track_mbids.imported
                     AND track_mbids.matcher_version < EXCLUDED.matcher_version
                   RETURNING 1"""
            # a value the database refuses drops its binding, never the page
            _page_write(cur, "track_mbid", items, lambda: write(items), lambda it: write([it]))
        return written

    # The categories an import takes, and their importers. Every one of them
    # verifies seals; nothing outside this map is imported.
    def _import_lyrics(self, conn, items: list[dict], batches: dict, authors: set) -> int:
        """Import the lyric vector sets whose every seal verifies and whose
        fields the gate takes (_lyric_set_refused), each where it replaces
        what this node holds of its track (lyric_set_replaces): a first-hand
        set is never replaced, an imported one by the master's or by its own
        author's newer; else the first kept stays. `authors` gains the
        author of each. None while this node's owner accepted no terms."""
        accepted = terms.accepted_version(conn)
        if accepted is None:
            logger.warning("sync import: %d lyric vector set(s) refused — this node's owner "
                           "accepted no terms", len(items))
            return 0
        batch_ok = self._batch_verifier(batches)
        taken: dict = {}
        refused = []
        for item in items:
            refusal = _lyric_set_refused(item, accepted, batch_ok)
            if refusal:
                why, of_its_seals = refusal
                logger.warning("sync import: dropping lyric vectors %s — %s%s",
                               str(item.get("track_uuid", "?"))[:8], why, self._served_by())
                if of_its_seals:
                    refused.append((item, why))
                continue
            at = max(_unix(batches[v["batch_root"]]["worker_date"]) for v in item["vectors"])
            first = taken.get(item["track_uuid"])
            if first is None or lyric_set_replaces((False, first[0]["author_pubkey"], first[1]),
                                                   item["author_pubkey"], at):
                taken[item["track_uuid"]] = (item, at)
            authors.add(item["author_pubkey"])
        self._remember_refusals(conn, refused,
                                lambda it: _lyric_set_authored_digest(it, batch_ok))
        if not taken:
            return 0
        with conn.cursor() as cur:
            cur.execute(sync_queries.LOCK_LYRIC_SETS.format(tracks="%s::text[]"), (list(taken),))
            held = self._held_lyrics(cur, list(taken))
            sets = [item for t, (item, at) in taken.items()
                    if lyric_set_replaces(held.get(t), item["author_pubkey"], at)]
            if not sets:
                return 0
            cur.execute("""INSERT INTO embedding_models (id, name, dimension) VALUES (%s, %s, %s)
                           ON CONFLICT DO NOTHING""",
                        (rs.LYRICS_MODEL_UUID, rs.LYRICS_MODEL_NAME, rs.LYRICS_DIM))
            self._insert_batches(cur, batches, {v["batch_root"] for it in sets for v in it["vectors"]})
            # a track the canon merged or removed meanwhile is not there to
            # take; those taken stay until the commit
            cur.execute("SELECT id::text FROM tracks WHERE id = ANY(%s::uuid[]) FOR KEY SHARE",
                        ([it["track_uuid"] for it in sets],))
            present = {r[0] for r in cur.fetchall()}
            sets = [it for it in sets if it["track_uuid"] in present]
            if not sets:
                return 0
            insert = f"""
                INSERT INTO lyrics_embeddings (track_id, model_id, vector, chunk_index, chunks,
                                               text_source, text_sha256, text_rule, precision,
                                               terms_version, imported, author_pubkey, signature,
                                               batch_root, merkle_proof)
                SELECT v.track_id::uuid, '{rs.LYRICS_MODEL_UUID}'::uuid, v.vector::halfvec(1024),
                       v.chunk_index, v.chunks, 'lrclib', v.sha, v.rule, v.precision::lyrics_precision,
                       v.terms, true, v.author, v.sig, v.root, v.proof::jsonb
                  FROM (VALUES %s) AS v(track_id, vector, chunk_index, chunks, sha, rule, precision,
                                        terms, author, sig, root, proof)
                 WHERE NOT EXISTS (SELECT 1 FROM lyrics_embeddings x
                                    WHERE x.track_id = v.track_id::uuid AND NOT x.imported)"""

            def write(items: list) -> None:
                # what a set replaces is an imported one: never this node's own
                cur.execute("""DELETE FROM lyrics_embeddings
                                WHERE imported AND track_id = ANY(%s::uuid[])""",
                            ([it["track_uuid"] for it in items],))
                psycopg2.extras.execute_values(cur, insert, [
                    (it["track_uuid"], self._vec_text(rs.halfvec_from_bytes(base64.b64decode(v["v"]))),
                     v["i"], it["chunks"], it["text_sha256"], it["text_rule"], it["precision"],
                     it["terms_version"], it["author_pubkey"], v["signature"], v["batch_root"],
                     psycopg2.extras.Json(v["proof"]))
                    for it in items for v in it["vectors"]], page_size=500)
            # a value the database refuses drops its set, never the page
            _page_write(cur, "lyric vectors", sets, lambda: write(sets), lambda it: write([it]))
            cur.execute("""SELECT count(DISTINCT track_id) FROM lyrics_embeddings
                            WHERE imported AND track_id = ANY(%s::uuid[])""",
                        ([it["track_uuid"] for it in sets],))
            return cur.fetchone()[0]

    _IMPORTERS = {
        "segments": _import_segments,
        "audio_features": _import_audio_features,
        "instruments": _import_instruments,
        "track_mbids": _import_track_mbids,
        "lyrics": _import_lyrics,
    }


def import_pushed(db_dsn: str, category: str, payload: dict, budget: int,
                  deliverer: Optional[str] = None,
                  carried: Optional[Callable[[dict, str, str], None]] = None) -> int:
    """Verify and import a payload a peer PUSHED to us.

    The receiving side of push-seeding deliberately reuses the pull path's
    import gate rather than growing a second one: same seal verification,
    same first-hand protection, same precedence rules. A pushed record gets
    exactly the scrutiny a pulled one does — the only difference is who
    started the conversation. Before that, the push is cut to what this
    node's own answer to an offer would have asked for
    (sync_queries.wanted_for_push): its tracklist, the gaps, the carry
    limit's room, the phantom switch — a pusher chooses nothing else.

    `deliverer` is the key that signed the push (None for an unsigned one),
    `carried` the server's witness sink: the authors' certificates the push
    carried go on record as delivered by that key (SyncClient._note_carried).
    """
    if category not in CARRY_CATEGORIES:
        raise ValueError(f"category not carryable: {category}")
    client = SyncClient(api_client=None, db_dsn=db_dsn, deliverer=deliverer, carried=carried)
    try:
        items = [it for it in payload.get("items") or [] if isinstance(it, dict)]
        kept = sync_queries.wanted_for_push(client._get_conn(), category, items, budget)
        if len(kept) < len(items):
            logger.info("carry push: %d of %d %s item(s) not asked for — dropped",
                        len(items) - len(kept), len(items), category)
        if not kept:
            return 0
        return client._import_items(category, answer_to(
            {**payload, "items": kept}, {it["track_uuid"] for it in kept}))
    finally:
        client._close_conn()
