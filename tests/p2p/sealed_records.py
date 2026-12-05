"""Sealed analysis records for tests that move them between nodes: one
author's segments, audio features, instruments (when asked) and track
binding for a track, signed as backend/sign_audio.py signs them, in one
Merkle batch, its root stamped by the test authority
(tests/p2p/test_witness.AUTHORITY) — what the import gate verifies end to
end. Not a test module."""

import math
import struct
import uuid
from datetime import datetime, timezone

import psycopg2.extras

from desktop.p2p import record_sig as rs
from tests.p2p.test_witness import AUTHORITY, ISSUER

DIM = 512
STAMPED_AT = "2026-11-09T10:00:00Z"
BOUND_AT = datetime(2026, 11, 9, 9, 30, tzinfo=timezone.utc)


def pub(key) -> str:
    return key.public_key().public_bytes_raw().hex()


def vector(seed: int) -> list:
    """A unit vector, as an analyser's segment is, in values float32 keeps
    exactly, so its hash survives the database's real[] and the wire's
    float32 bytes."""
    raw = [(seed * 37 + i) % 997 + 1 for i in range(DIM)]
    norm = math.sqrt(sum(x * x for x in raw))
    return list(struct.unpack(f"<{DIM}f", struct.pack(f"<{DIM}f", *(x / norm for x in raw))))


def _vec(values: list) -> str:
    return "[" + ",".join(repr(v) for v in values) + "]"


def seal_track(cur, author_key, track: str, model: str, *, recording: str,
               first_hand: bool = False, chromaprint: str = "AQAAsealed",
               duration: int = 95, segments: int = 3, analysis_version: int = 2,
               stretch: float = 1.0, instruments: dict = None,
               instruments_version: int = 2, matcher_version: int = rs.MATCHER_VERSION) -> str:
    """An author's whole analysis of `track` on this node: its source (the
    author's own file when `first_hand`, else imported), the mean and
    `segments` sealed segments, sealed features, sealed `instruments` (at
    `instruments_version`) when given, and a sealed binding to `recording`
    (made by `matcher_version`).
    `stretch` (a power of two, so float32 keeps the values) scales the
    segment vectors off the unit sphere, validly sealed all the same.
    Returns the batch root."""
    author = pub(author_key)
    cur.execute("""INSERT INTO analysis_sources (track_id, chromaprint, duration_seconds,
                                                 grid_version, imported)
                   VALUES (%s, %s, %s, %s, %s) RETURNING id""",
                (track, chromaprint, duration, rs.GRID_VERSION, not first_hand))
    source = cur.fetchone()[0]
    cur.execute("""INSERT INTO embeddings (track_id, model_id, vector, analysis_source_id,
                                           analysis_version)
                   VALUES (%s, %s, %s::vector, %s, %s) RETURNING id""",
                (track, model, _vec(vector(99)), source, analysis_version))
    embedding = cur.fetchone()[0]

    signed = []                                   # (kind, key, signature)
    held = [[x * stretch for x in vector(i)] for i in range(segments)]
    for i in range(segments):
        raw = rs.vector_to_bytes(held[i])
        payload = rs.segment_payload(author, track, chromaprint, duration, model, i,
                                     rs.vector_hash(raw), grid_version=rs.GRID_VERSION)
        signed.append(("segment", i, rs.sign(payload, author_key)))
    features = {c: None for c in rs.FEATURE_ORDER}
    features.update(bpm=120.5, energy=0.25)
    signed.append(("features", None, rs.sign(rs.features_payload(
        author, track, chromaprint, duration, analysis_version,
        rs.blake2b_hex(rs.canonical_features_blob(features))), author_key)))
    if instruments is not None:
        signed.append(("instruments", None, rs.sign(rs.instruments_payload(
            author, track, chromaprint, duration, instruments_version,
            rs.blake2b_hex(rs.canonical_instruments_blob(instruments))), author_key)))
    binding = {"recording_mbid": recording, "confidence": "name_exact", "matcher_version": matcher_version}
    signed.append(("binding", None, rs.sign(rs.enrichment_payload(
        author, "track_mbid", track, "",
        rs.blake2b_hex(rs.canonical_enrichment_blob("track_mbid", binding)), BOUND_AT), author_key)))

    root, proofs = rs.merkle_tree([rs.record_leaf(sig) for _k, _i, sig in signed])
    ip_hash = str(uuid.uuid4())
    cur.execute("""INSERT INTO signing_batches (batch_root, author_pubkey, worker_date, ip_hash,
                                                worker_sig, authority, timestamp_version)
                   VALUES (%s, %s, %s, %s, %s, %s, 2)""",
                (root, author, STAMPED_AT, ip_hash,
                 AUTHORITY.sign(rs.timestamp_payload(root, STAMPED_AT, ip_hash)).hex(), ISSUER))
    for (kind, i, sig), proof in zip(signed, proofs):
        seal = (author, sig, root, psycopg2.extras.Json(proof))
        if kind == "segment":
            cur.execute("""INSERT INTO embedding_segments (embedding_id, segment_index, vector,
                                                           author_pubkey, signature, batch_root,
                                                           merkle_proof)
                           VALUES (%s, %s, %s::vector, %s, %s, %s, %s)""",
                        (embedding, i, _vec(held[i]), *seal))
        elif kind == "features":
            cur.execute("""INSERT INTO audio_features (track_id, bpm, energy, analysis_source_id,
                                                       analysis_version, author_pubkey, signature,
                                                       batch_root, merkle_proof)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                        (track, features["bpm"], features["energy"], source, analysis_version,
                         *seal))
        elif kind == "instruments":
            cur.execute("""INSERT INTO track_instruments (track_id, instruments, analysis_source_id,
                                                          analysis_version, author_pubkey, signature,
                                                          batch_root, merkle_proof)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                        (track, psycopg2.extras.Json(instruments), source, instruments_version,
                         *seal))
        else:
            cur.execute("""INSERT INTO track_mbids (recording_mbid, track_id, confidence, matcher_version,
                                                    created_at, author_pubkey, signature, batch_root,
                                                    merkle_proof, imported)
                           VALUES (%s, %s, 'name_exact', %s, %s, %s, %s, %s, %s, %s)""",
                        (recording, track, matcher_version, BOUND_AT, *seal, not first_hand))
    return root


def binding_v2(author_key, track: str, recording: str, confidence: str = "overlap_verified") -> dict:
    """A binding as its author sealed it before track_mbid v3 (CANON-CLASSICAL,
    2026-11-19) — no matcher version, signed over the v2 grammar — alone in a
    Merkle batch stamped by the test authority, as a pull envelope: what seed
    v4 carries. Its proof and stamp verify; this release rebuilds its
    signature's bytes in v3."""
    author = pub(author_key)
    content = rs.blake2b_hex("|".join(rs._fmt_feature(v) for v in (recording, confidence)).encode())
    sig = rs.sign(":".join(["sautium-record", "v2", "track_mbid", author, track, "", content,
                            rs._fmt_fetched_at(BOUND_AT)]).encode(), author_key)
    root, proofs = rs.merkle_tree([rs.record_leaf(sig)])
    ip_hash = str(uuid.uuid4())
    batch = {"author_pubkey": author, "worker_date": STAMPED_AT, "ip_hash": ip_hash,
             "worker_sig": AUTHORITY.sign(rs.timestamp_payload(root, STAMPED_AT, ip_hash)).hex(),
             "authority": ISSUER, "timestamp_version": 2}
    item = {"track_uuid": track, "recording_mbid": recording, "confidence": confidence,
            "fetched_at": BOUND_AT.isoformat(), "author_pubkey": author, "signature": sig,
            "batch_root": root, "merkle_proof": proofs[0]}
    return {"category": "track_mbids", "items": [item], "batches": {root: batch}, "authors": {}}
