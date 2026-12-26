"""Signed audio-analysis records — the attribution + content-address layer.

Phase 1 of enrichment signing (see docs/design/P2P-SYNC-INTEGRITY.md). A
signature proves *who* produced the data and *from what material*; it is
weight, never proof of truth — truth is established by a verifier who owns
the same material and recomputes.

THE SIGNED UNIT IS THE SEGMENT, NOT THE MEAN. CLAP analysis is windowed: a
track is a canonical 10s grid (window i = [i*10s, i*10s+10s) from the track
start), and embedding_segments stores a position-indexed SUBSET (K by
duration). The track-level embedding is the mean of that subset — and the
mean is NOT verifiable, because two honest nodes that sampled different K
produce different means from the same audio. Each segment, by contrast, is
CLAP(PCM[i*10s:(i+1)*10s], model): fully deterministic given the whole-track
PCM, the index and the model. So we sign per segment; a peer recomputes any
segment and confirms it. Each node computes its own mean locally from the
segments it holds.

CONTENT-ADDRESS STAYS WHOLE-TRACK: the material declaration is the AcoustID
chromaprint of the analysed audio (fpcalc over the whole-track decode) plus
its duration in whole seconds. The fingerprint is a public recording
identity, not a possession proof of exact bytes — any node's decode of the
same material reproduces it, where the BLAKE2b PCM hash that stood beside it
until 2026-09-18 changed with the decoder build and with every lossy decode.
Whole-track because segment_index is only definable in the whole-track
frame; the 48k-mono analysis frame is a derivation defined by grid_version.
Per-segment signing needs no Merkle root — nodes hold different subsets, so
each segment is signed independently and travels self-contained.

Only hashes and IDs enter the signed string — never raw floats — so the
payload is byte-stable across signer and verifier. Float determinism lives
only in vector_hash / features_hash / instruments_hash, taken over
fixed-layout bytes.

Producer (signing) AND verifier (import) contract in one file. MIRRORED at
desktop/p2p/record_sig.py — the launcher build cannot import backend modules;
keep both copies in step, byte for byte below the header.
"""

import datetime
import hashlib
import json
import re
import struct
from typing import Optional

# Record payload formats, one version per record kind, so a change to one
# kind never invalidates another's seals. No record carries its version —
# every verifier rebuilds the payload at the current constant, so a bump is a
# re-sign of that kind and an older format of it has no verifier.
#   segment v2 (2026-07-06): duration_seconds joined the content-address
#   section (the receiver's cheap import gate must be tamper-evident);
#   segment v3 (2026-09-18): pcm_hash left it — the chromaprint alone is the
#   material address (module docstring); every audio seal was re-made.
#   features v3: the segments' grammar of 2026-09-18, under their version.
#   features v4 (2026-11-10): the five zero-shot and instrument fields left
#   the record (FEATURE_ORDER) — moods, the vocal score and danceability are
#   derived from the segments a node holds and are no record at all, and the
#   instruments are a record of their own.
#   instruments v1 (2026-11-10): the instrument tagger's raw score per label.
#   track_mbid v3 (2026-11-18, CANON-CLASSICAL): the matcher's methodology
#   that made the binding (matcher_version) is inside the signed bytes, so a
#   binding of a newer matcher replaces an imported one of an older.
#   lyrics_vector v1 (2026-12-12, LYRICS-VEC-1): one chunk's BGE-M3 vector
#   of a track's lyric, keyed by the text's hash, never the text.
#   album and album_track (enrichment v2) were sealed until 2026-12-08 and
#   are no kinds since (CARRY-BY-ID-1): no node verified them, and their one
#   reader, the carry's album condition, is gone.
SEGMENT_RECORD_VERSION = 3
FEATURES_RECORD_VERSION = 4
INSTRUMENTS_RECORD_VERSION = 1
TRACK_MBID_RECORD_VERSION = 3
LYRICS_VECTOR_RECORD_VERSION = 1
_ENRICHMENT_VERSION = {"track_mbid": TRACK_MBID_RECORD_VERSION}

# The newest analysis methodology of each per-track record kind this release
# computes — audio_analysis.ANALYSIS_VERSION and ensemble_instruments.
# INSTRUMENTS_ANALYSIS_VERSION, pinned to them by test. A sealed imported
# record of an older methodology is replaced by one of a newer
# (sync_queries.KEPT_RECORD), so the newest is the ceiling the import gate
# holds a record to, as it holds a bundle to GRID_VERSION: a seal over a
# methodology no release computes would replace every imported record of its
# kind and keep the honest ones out for good. A newer release's records reach
# a node when the node updates.
FEATURES_ANALYSIS_VERSION = 3
INSTRUMENTS_ANALYSIS_VERSION = 2
# The canon matcher's methodology a track_mbid binding carries, by the same
# rule: 1 the matcher before 2026-11-18, 2 CANON-CLASSICAL's (a lengthless
# recording no duration evidence, the numeral rule, the positional tier), 3
# CANON-COST-2's (2026-12-01: a candidate's track whose recording MusicBrainz
# credits otherwise is a candidate; a grouped album's own tracks first in the
# re-pick and in the track layer's per-file stamp), 4 CANON-MEND-1's
# (2026-12-24: the group asked for by the files' own album tag; a lone inexact
# hit no proof of the artist, one remix never another; a special-purpose
# artist nobody's candidate), 5 CANON-MEND-3's (2026-12-25: a version named on
# one side alone — live, a demo, acoustic, without the voice — another
# recording; a group of another name, and an artist only near in name, borne
# out by the lengths; of two tracks of one recording the exactly titled bound).
MATCHER_VERSION = 5

# The Worker timestamp string format. v2 (2026-07-10) appends the submitter's
# ip_hash (uuid5(NAMESPACE, "ip:"+ip), computed by the Worker) after the date —
# accountability for who notarized a batch. MIRRORS worker/verify.js
# TIMESTAMP_VERSION (they must match); decoupled from BIRTH_CERT_VERSION and
# from the record format above, so neither a birth-cert nor a record-format
# bump desyncs the notary.
TIMESTAMP_VERSION = 2

# Canonical grid identity: WINDOW_SECONDS=10, evenly-spaced-subset strategy
# (embeddings.segment_grid_indices). Bump when the grid definition changes so
# a verifier knows which windowing a signature refers to.
GRID_VERSION = 1

# The one model a segment is of (config.embedding_model, the one CLAP
# model_cache loads; pinned to them by test): a track's grid in another
# model's space compares with no grid of this one, so a holder serves this
# model's grid alone and the import gate takes no other (SYNC-SEAL-2, B-467: a holder
# of two models' grids served them as one bundle under the first's fields,
# and every asker dropped it at every sync). Its id is
# uuid_utils.embedding_model_uuid of the name.
SEGMENT_MODEL_NAME = "laion/clap-htsat-unfused"
SEGMENT_MODEL_UUID = "389b93e6-7387-5c65-bef6-4efc6088472d"


def blake2b_hex(data: bytes) -> str:
    """32-byte BLAKE2b digest, hex. The content-hash primitive throughout."""
    return hashlib.blake2b(data, digest_size=32).hexdigest()


def vector_hash(vector_bytes: bytes) -> str:
    """Hash of a stored vector's raw float32 bytes (pgvector round-trips them
    exactly), binding the segment's actual values into its signature."""
    return blake2b_hex(vector_bytes)


def vector_to_bytes(values) -> bytes:
    """Canonical byte layout of a vector: float32 little-endian. These are the
    exact bytes vector_hash covers and the sync wire carries (base64) — one
    layout on both ends, so a verifier never re-derives floats from text."""
    return struct.pack(f"<{len(values)}f", *values)


def vector_from_bytes(raw: bytes) -> list:
    """Inverse of vector_to_bytes."""
    return list(struct.unpack(f"<{len(raw) // 4}f", raw))


def vector_text_values(text: str) -> list:
    """The values of a stored vector or halfvec as pgvector prints it
    ('[0.25,-0,…]'): the one reading every seal's vector hash is computed
    over and every holder serves the bytes of, so the signer and the serve
    path agree to the byte. Each value keeps its sign: pgvector prints a
    negative zero as '-0', which a JSON reader takes for the integer 0 and
    packs as +0 — another byte than the seal's, so every lyric set holding
    one was refused as "seal invalid" by every importer (B-463, 2026-12-15).
    pgvector prints a float32's shortest decimal, which packs back to the
    stored value exactly, a half's too."""
    return [float(x) for x in text.strip("[]").split(",")]


# fpcalc's compressed fingerprint is URL-safe base64 (standard base64 passes
# too). The alphabet is load-bearing twice: the payload is ':'-joined, and the
# database keys the row on decode(chromaprint, 'escape'), where a backslash
# would read as an escape sequence instead of a byte of the text.
_CHROMAPRINT_RE = re.compile(r"[A-Za-z0-9+/=_-]+")


def _guard_chromaprint(chromaprint: Optional[str]) -> str:
    """The fingerprint of the material declaration: required, and in the
    fingerprint alphabet. Anything else is not a record this format can
    express — the caller drops it instead of signing or verifying it."""
    if not chromaprint or not _CHROMAPRINT_RE.fullmatch(chromaprint):
        raise ValueError("chromaprint missing or outside the fingerprint alphabet")
    return chromaprint


def _fmt_duration(duration_seconds: Optional[int]) -> str:
    """Whole seconds as a byte-stable string ('-' when unknown). Integer by
    design — the field feeds a ±5% import gate, and floats are a determinism
    hazard in signed strings."""
    return "-" if duration_seconds is None else str(int(duration_seconds))


def segment_payload(
    author_pubkey_hex: str,
    track_uuid: str,
    chromaprint: Optional[str],
    duration_seconds: Optional[int],
    model_uuid: str,
    segment_index: int,
    vector_hash_hex: str,
    grid_version: int = GRID_VERSION,
) -> bytes:
    """The exact bytes the author signs for one CLAP segment. author_pubkey is
    bound INTO the payload so the signature is an intrinsic statement by a named
    identity — evidence in a flag report names its author without relying on an
    external column. (It does not, and cannot, prevent re-signing deterministic
    public content; authorship theft is caught by timestamp priority.)
    chromaprint + duration form the material declaration."""
    return ":".join([
        "sautium-record", f"v{SEGMENT_RECORD_VERSION}", "segment", author_pubkey_hex.lower(),
        track_uuid.lower(), _guard_chromaprint(chromaprint),
        _fmt_duration(duration_seconds),
        model_uuid.lower(), str(grid_version), str(segment_index),
        vector_hash_hex.lower(),
    ]).encode("utf-8")


def features_payload(
    author_pubkey_hex: str,
    track_uuid: str,
    chromaprint: Optional[str],
    duration_seconds: Optional[int],
    analysis_version: int,
    features_hash_hex: str,
) -> bytes:
    """The bytes the author signs for a track's audio_features row — a
    parallel per-track record under the same whole-track content-address."""
    return ":".join([
        "sautium-record", f"v{FEATURES_RECORD_VERSION}", "features", author_pubkey_hex.lower(),
        track_uuid.lower(), _guard_chromaprint(chromaprint),
        _fmt_duration(duration_seconds),
        str(analysis_version), features_hash_hex.lower(),
    ]).encode("utf-8")


def instruments_payload(
    author_pubkey_hex: str,
    track_uuid: str,
    chromaprint: Optional[str],
    duration_seconds: Optional[int],
    analysis_version: int,
    instruments_hash_hex: str,
) -> bytes:
    """The bytes the author signs for a track's track_instruments row — the
    instrument tagger's output, a per-track record of its own under the same
    whole-track content-address. analysis_version is the tagger's
    methodology, not the features'."""
    return ":".join([
        "sautium-record", f"v{INSTRUMENTS_RECORD_VERSION}", "instruments",
        author_pubkey_hex.lower(), track_uuid.lower(), _guard_chromaprint(chromaprint),
        _fmt_duration(duration_seconds),
        str(analysis_version), instruments_hash_hex.lower(),
    ]).encode("utf-8")


# -- Lyric vectors (LYRICS-VEC-1) ---------------------------------------------
#
# What travels of a lyric is its vector and nothing that reads back as the
# text: no text, no chunk of it, no id of the site it came from (LYRICS-1
# § 5.2). The text is named by the sha256 of its prepared form — what a node
# that fetched the same text for itself compares, never what one without it
# can use. The record is per chunk, and says how many chunks its track's
# text made, so a bundle missing one is no bundle. It names the precision
# the vector was computed at (the recompute check's threshold depends on it;
# '-' for a vector made before anyone recorded it) and the terms version its
# author accepted (LEGAL-TERMS-1 § 4): notice to every holder, and the gate
# takes no version newer than its own owner accepted.

# The rule of the text a vector is computed from: lyrics_embeddings
# .prepare_lyrics_text and its chunker (MAX_TOKENS_PER_CHUNK,
# MAX_CHUNKS_PER_TRACK), as GRID_VERSION is the segments' windowing. Bumped
# with any change to either; the gate takes this rule alone.
LYRICS_TEXT_RULE = 1
# The one model a lyric vector is of, at its pinned revision (model_cache
# .HUB_REVISIONS, pinned to it by test): a query is embedded by the asker's
# own copy, and no other space ranks with it.
LYRICS_MODEL_NAME = "BAAI/bge-m3"
LYRICS_MODEL_REVISION = "5617a9f61b028005a4858fdac845db406aefb181"
# Its id (uuid_utils.embedding_model_uuid of the name, pinned by test)
LYRICS_MODEL_UUID = "d75e5810-c090-573a-a55c-2e3282a98896"
LYRICS_DIM = 1024
# The precisions an encoder computes at (device.get_model_dtype), as the
# record names them; None is the row's "not recorded".
LYRICS_PRECISIONS = ("fp32", "bf16", "fp16")
# A track's text makes at most this many chunks (lyrics_embeddings
# .MAX_CHUNKS_PER_TRACK, pinned to it by test).
LYRICS_MAX_CHUNKS = 3

_SHA256_RE = re.compile(r"[0-9a-f]{64}")


def halfvec_to_bytes(values) -> bytes:
    """A lyric vector's canonical bytes: IEEE half precision, little-endian
    — what pgvector's halfvec stores, so a stored vector's values pack back
    exactly and vector_hash covers what the wire carries."""
    return struct.pack(f"<{len(values)}e", *values)


def halfvec_from_bytes(raw: bytes) -> list:
    """Inverse of halfvec_to_bytes."""
    return list(struct.unpack(f"<{len(raw) // 2}e", raw))


def lyrics_vector_payload(
    author_pubkey_hex: str,
    track_uuid: str,
    text_sha256_hex: str,
    text_rule: int,
    model_uuid: str,
    model_revision: str,
    precision: Optional[str],
    chunk_index: int,
    chunks: int,
    vector_hash_hex: str,
    terms_version: int,
) -> bytes:
    """The bytes the author signs for one chunk's lyric vector (the
    segments' grammar). ValueError for a field this format cannot express:
    the caller drops the record instead of signing or verifying it."""
    if not _SHA256_RE.fullmatch(text_sha256_hex or ""):
        raise ValueError("a text hash is 64 lower-case hex digits")
    if precision is not None and precision not in LYRICS_PRECISIONS:
        raise ValueError("a precision this format does not name")
    if not (0 < chunks <= LYRICS_MAX_CHUNKS and 0 <= chunk_index < chunks):
        raise ValueError("a chunk outside its track's chunks")
    if not (isinstance(terms_version, int) and terms_version > 0):
        raise ValueError("a terms version is a positive whole number")
    return ":".join([
        "sautium-record", f"v{LYRICS_VECTOR_RECORD_VERSION}", "lyrics_vector",
        author_pubkey_hex.lower(), track_uuid.lower(), text_sha256_hex,
        str(int(text_rule)), model_uuid.lower(), model_revision.lower(),
        precision or "-", f"{int(chunk_index)}/{int(chunks)}",
        vector_hash_hex.lower(), str(terms_version),
    ]).encode("utf-8")


# Fixed order for the audio_features content hash — signer and verifier must
# agree byte-for-byte. analysis_version rides in the payload, not the blob.
FEATURE_ORDER = [
    "bpm", "key", "mode", "key_confidence", "energy", "energy_db", "brightness",
    "dynamic_range_db", "zero_crossing_rate",
]


def _fmt_feature(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float):
        return repr(v)
    if isinstance(v, (dict, list)):
        return json.dumps(v, sort_keys=True, separators=(",", ":"))
    return str(v)


def canonical_features_blob(row: dict) -> bytes:
    """Byte-stable serialization whose hash enters the features payload. `row`
    may be a DB row or a sync wire item — FEATURE_ORDER values survive the
    JSON round-trip exactly (floats keep their shortest repr), so signer and
    verifier hash the same bytes."""
    return "|".join(_fmt_feature(row[c]) for c in FEATURE_ORDER).encode("utf-8")


def canonical_instruments_blob(instruments: dict) -> bytes:
    """Byte-stable serialization whose hash enters the instruments payload:
    the label → score map as sorted compact JSON, the form a JSONB map was
    re-dumped in inside every features seal before v4, so a DB row and a
    wire item hash the same bytes. An empty map is a record (audio the
    tagger finds nothing in)."""
    if not isinstance(instruments, dict):
        raise ValueError("an instruments record is a map of label to score")
    return _fmt_feature(instruments).encode("utf-8")


# -- Enrichment records --------------------------------------------------------
#
# The sealed canon layer around pushed analysis (carry v4): the
# track↔recording binding. It says something DIFFERENT from
# the audio records above, and the difference is the whole design. A segment
# signature is a derivation claim: "I computed this vector from this exact
# PCM", and a verifier with the same file can redo it. Nobody derives a canon
# row: the node observed it, and all it can honestly assert is "at this
# instant, my canon held this".
#
# So the payload binds three things and no material hash: WHO relayed it, WHAT
# they relayed (content hash), and WHEN (fetched_at — created_at for this
# kind). fetched_at lives INSIDE the signed bytes rather than beside them,
# because freshness is the entire basis on which one copy beats another — a
# timestamp an importer could edit would decide precedence while the
# signature went on looking valid.
#
# What this buys is attribution, not verifiability: a fabricated row is
# indistinguishable from a real one until someone checks, but it is never
# anonymous, and one DELETE by author_pubkey removes everything a bad relay
# ever introduced.
#
# The Last.fm-fetched kinds (artist_bio, artist_tag, similar_artist,
# track_stat, genre_description) were sealed under this grammar until
# 2026-09-19 and left the network then: Last.fm's API terms do not allow
# redistributing its answers, so those tables are node-local now and carry no
# seal columns at all (migration 019). The grammar is unchanged — the
# remaining kinds verify exactly as before.

ENRICHMENT_KINDS = ("track_mbid",)


def _fmt_fetched_at(fetched_at) -> str:
    """Whole seconds, UTC, RFC3339-ish. Sub-second precision would survive the
    signer and not the JSON round-trip through the wire, and a signature that
    depends on what a serialiser did to a microsecond is not a signature.
    ValueError for a text or an instant that is no time here."""
    if fetched_at is None:
        return ""
    if isinstance(fetched_at, str):
        # The wire carries whatever the serialiser produced — isoformat gives
        # "+00:00" where the signer wrote "Z". Re-render rather than trust the
        # spelling: the format belongs to this contract, not to whichever JSON
        # encoder the row passed through, and a signature that depends on that
        # would verify on one path and fail on the other.
        fetched_at = datetime.datetime.fromisoformat(
            fetched_at.replace("Z", "+00:00"))
    if fetched_at.tzinfo is None:
        fetched_at = fetched_at.replace(tzinfo=datetime.timezone.utc)
    try:
        fetched_at = fetched_at.astimezone(datetime.timezone.utc)
    except OverflowError:
        raise ValueError("a time outside the calendar in UTC") from None
    return fetched_at.strftime("%Y-%m-%dT%H:%M:%SZ")


def enrichment_payload(
    author_pubkey_hex: str,
    kind: str,
    entity_uuid: str,
    source: str,
    content_hash_hex: str,
    fetched_at,
) -> bytes:
    """The bytes an author signs for one enrichment row.

    `entity_uuid` is the track the row hangs off; `source` is the provider
    name as stored — "" for the one remaining kind, kept in the bytes so the
    v2 grammar stays what it was."""
    if kind not in ENRICHMENT_KINDS:
        raise ValueError(f"unknown enrichment kind: {kind}")
    return ":".join([
        "sautium-record", f"v{_ENRICHMENT_VERSION[kind]}", kind, author_pubkey_hex.lower(),
        entity_uuid.lower(), (source or "").lower(),
        content_hash_hex.lower(), _fmt_fetched_at(fetched_at),
    ]).encode("utf-8")


# Per-kind field order for the content hash. Signer and verifier must agree
# byte-for-byte, so this is a contract, not a convenience — appending a field
# invalidates every existing signature of that kind and needs a version bump.
# Field names are the WIRE names, not the column names, and deliberately so:
# a peer verifies what it received.
ENRICHMENT_ORDER = {
    # entity: track_uuid. `source` is "" and fetched_at = created_at. It
    # travels (v4). confidence is inside the signed bytes — an unsigned tier
    # could be inflated in transit, and so is matcher_version (track_mbid
    # v3): a stale binding must not pass for a newer one.
    "track_mbid":        ["recording_mbid", "confidence", "matcher_version"],
}


def canonical_enrichment_blob(kind: str, row: dict) -> bytes:
    """Byte-stable serialization of an enrichment row's payload fields.

    Reuses _fmt_feature: the same repr rules that survived the audio blob's
    JSON round-trip apply here for exactly the same reason."""
    order = ENRICHMENT_ORDER.get(kind)
    if order is None:
        raise ValueError(f"unknown enrichment kind: {kind}")
    return "|".join(_fmt_feature(row.get(c)) for c in order).encode("utf-8")


def record_leaf(signature_hex: str) -> str:
    """Merkle leaf for a signed record: hash of its author signature (which
    already commits to the payload and the key). The batch tree is built over
    these leaves; its root is what the Worker timestamps."""
    return blake2b_hex(bytes.fromhex(signature_hex))


def merkle_tree(leaves: list):
    """Build a binary Merkle tree over leaf hex-hashes. Returns
    (root_hex, proofs) where proofs[i] is the inclusion proof for leaves[i]:
    a list of [sibling_hex, side] pairs, side 'L'/'R' = sibling on the
    left/right. Odd layers duplicate the last node. Returns (None, []) empty."""
    if not leaves:
        return None, []
    layers = [[bytes.fromhex(h) for h in leaves]]
    while len(layers[-1]) > 1:
        cur = layers[-1]
        if len(cur) % 2:
            cur = cur + [cur[-1]]
            layers[-1] = cur
        layers.append([
            hashlib.blake2b(cur[i] + cur[i + 1], digest_size=32).digest()
            for i in range(0, len(cur), 2)
        ])
    root = layers[-1][0].hex()

    proofs = []
    for li in range(len(leaves)):
        proof, idx = [], li
        for depth in range(len(layers) - 1):
            sib = idx ^ 1
            side = "L" if idx % 2 else "R"      # where the SIBLING sits
            proof.append([layers[depth][sib].hex(), side])
            idx //= 2
        proofs.append(proof)
    return root, proofs


# The steps a proof may have: one a doubling of its batch, so 64 is more
# leaves than there are. sign_audio's largest batch (250 000 records) makes 18.
PROOF_MAX_STEPS = 64
_SIBLING = re.compile(r"[0-9a-f]{64}")


def _as_written(proof) -> bool:
    """Whether a proof is spelled as merkle_tree spells one: a list of at most
    PROOF_MAX_STEPS steps, each a list of the sibling's 64 lower-case hex
    characters and its side. A proof is stored and served again as it came,
    and the hash reads less than it is given — bytes.fromhex skips spaces,
    any side but "L" counts as right, a map's two keys unpack as a step — so
    what the text holds is asked here, not what it decodes to."""
    return (isinstance(proof, list) and len(proof) <= PROOF_MAX_STEPS
            and all(isinstance(step, list) and len(step) == 2
                    and isinstance(step[0], str) and _SIBLING.fullmatch(step[0])
                    and isinstance(step[1], str) and step[1] in ("L", "R")
                    for step in proof))


def verify_proof(leaf_hex: str, proof: list, root_hex: str) -> bool:
    """Check a Merkle inclusion proof: leaf is in the tree with this root,
    and the proof is written as merkle_tree writes one."""
    if not _as_written(proof):
        return False
    try:
        h = bytes.fromhex(leaf_hex)
        for sib_hex, side in proof:
            sib = bytes.fromhex(sib_hex)
            pair = (sib + h) if side == "L" else (h + sib)
            h = hashlib.blake2b(pair, digest_size=32).digest()
        return h.hex() == root_hex
    except (ValueError, TypeError):
        return False


def timestamp_payload(root_hex: str, date_iso: str, ip_hash: str,
                      version: int = TIMESTAMP_VERSION) -> bytes:
    """The bytes the Worker (master authority) signs to notarize a batch root
    at a date, bound to the submitter's ip_hash — domain-separated from birth
    certs by the prefix. ip_hash is the Worker's peppered pseudonym of the
    submitter's address (the only party that sees the client IP):
    accountability for who notarized the batch, not a claim about who
    analyzed the audio. Versioned per BATCH (signing_batches.timestamp_version,
    in step with worker/verify.js TIMESTAMP_VERSION for new stamps): a bump
    adds a format here and invalidates nothing already issued. Decoupled
    from the record format — a record-format bump must not desync the Worker."""
    if version != 2:
        raise ValueError(f"unsupported timestamp payload version {version}")
    return (f"sautium-timestamp:v2:{root_hex.lower()}:"
            f"{date_iso}:{ip_hash.lower()}").encode("utf-8")


def verify_timestamp(root_hex: str, date_iso: str, ip_hash: str,
                     signature_hex: str, authority_pubkey_hex: str,
                     version: int = TIMESTAMP_VERSION) -> bool:
    """Check the Worker's countersignature over {root, date, ip_hash} in the
    payload format the batch was issued under; an unknown format verifies as
    False, never raises."""
    try:
        payload = timestamp_payload(root_hex, date_iso, ip_hash, version)
    except ValueError:
        return False
    return verify(payload, signature_hex, authority_pubkey_hex)


def verify_seal(payload: bytes, signature_hex: str, author_pubkey_hex: str,
                merkle_proof: list, batch_root_hex: str,
                worker_date: str, worker_ip_hash: str, worker_sig_hex: str,
                worker_authority_hex: str, trusted_authorities: list,
                worker_version: int = TIMESTAMP_VERSION) -> bool:
    """Full seal check for one record, in order:
      1. the author signed this exact content (author_pubkey is bound in the
         payload, so this also names the author),
      2. the record is included in its batch (Merkle proof → batch_root),
      3. that batch root was timestamped by a TRUSTED authority at worker_date,
         bound to the submitter's worker_ip_hash.
    Together they establish the priority claim: 'author_pubkey analyzed this
    content, sealed no later than worker_date.' A re-signer of the same public
    content necessarily lands in a different batch with a later stamp — the
    seal is what a verifier checks to know who was first."""
    return bool(
        worker_authority_hex in trusted_authorities
        and verify(payload, signature_hex, author_pubkey_hex)
        and verify_proof(record_leaf(signature_hex), merkle_proof, batch_root_hex)
        and verify_timestamp(batch_root_hex, worker_date, worker_ip_hash,
                             worker_sig_hex, worker_authority_hex,
                             worker_version))


def sign(payload: bytes, private_key) -> str:
    """Ed25519-sign a canonical payload; returns hex signature."""
    return private_key.sign(payload).hex()


def verify(payload: bytes, signature_hex: str, author_pubkey_hex: str) -> bool:
    """Cryptographic check that `payload` was signed by author_pubkey. Proves
    authorship only — the key's trust/weight is a separate layer. The node's
    one verify (node_identity.verify_signature: no small-order key)."""
    from desktop.node_identity import verify_signature
    try:
        return verify_signature(payload, bytes.fromhex(signature_hex), author_pubkey_hex)
    except (ValueError, TypeError):
        return False
