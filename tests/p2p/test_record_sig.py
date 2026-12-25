"""Record payload grammar — the bytes an author signs and every import gate
rebuilds. Pure logic: exact bytes for fixed inputs, one version per record
kind, the features blob of v4 and the instruments blob, the fingerprint
guard, the two copies in step."""

import hashlib
import json
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import backend.record_sig as rs
from desktop.p2p import record_sig as launcher_mirror

REPO = Path(__file__).resolve().parents[2]
AUTHOR = "ab" * 32
TRACK = "551248F6-64F6-539D-A4E1-840581D55266"
MODEL = "0f3d8c1e-2a4b-5c6d-8e7f-90a1b2c3d4e5"
FINGERPRINT = "AQADtEmSJEmS_5EOzo-Q7f8Hw1-gj0EbZKLA"
VECTOR_HASH = "cd" * 32
FEATURES_HASH = "ef" * 32
INSTRUMENTS_HASH = "12" * 32


def test_copies_are_byte_identical():
    backend_copy = (REPO / "backend" / "record_sig.py").read_bytes()
    launcher_copy = (REPO / "desktop" / "p2p" / "record_sig.py").read_bytes()
    assert backend_copy == launcher_copy


def test_each_kind_has_a_version_of_its_own():
    assert (rs.SEGMENT_RECORD_VERSION, rs.FEATURES_RECORD_VERSION,
            rs.INSTRUMENTS_RECORD_VERSION, rs.LYRICS_VECTOR_RECORD_VERSION,
            rs.TRACK_MBID_RECORD_VERSION, rs.MATCHER_VERSION) == (3, 4, 1, 1, 3, 5)
    assert not hasattr(rs, "AUDIO_RECORD_VERSION")
    assert not hasattr(rs, "ENRICHMENT_RECORD_VERSION")


def test_segment_payload_v3_bytes():
    payload = rs.segment_payload(AUTHOR.upper(), TRACK, FINGERPRINT, 189, MODEL, 7,
                                 VECTOR_HASH)
    assert payload == (
        f"sautium-record:v3:segment:{AUTHOR}:{TRACK.lower()}:{FINGERPRINT}:189:"
        f"{MODEL}:{rs.GRID_VERSION}:7:{VECTOR_HASH}").encode()


def test_features_payload_v4_bytes():
    payload = rs.features_payload(AUTHOR, TRACK, FINGERPRINT, None, 2, FEATURES_HASH)
    assert payload == (
        f"sautium-record:v4:features:{AUTHOR}:{TRACK.lower()}:{FINGERPRINT}:-:2:"
        f"{FEATURES_HASH}").encode()


def test_instruments_payload_v1_bytes():
    payload = rs.instruments_payload(AUTHOR.upper(), TRACK, FINGERPRINT, 241, 2,
                                     INSTRUMENTS_HASH.upper())
    assert payload == (
        f"sautium-record:v1:instruments:{AUTHOR}:{TRACK.lower()}:{FINGERPRINT}:241:2:"
        f"{INSTRUMENTS_HASH}").encode()


def test_lyrics_vector_payload_v1_bytes():
    """The segments' grammar, keyed by the track and the text's hash — no
    text, no chunk of it, no site's id: the chunk with its track's count, the
    precision ('-' where none was recorded), the terms version last."""
    payload = rs.lyrics_vector_payload(AUTHOR.upper(), TRACK, VECTOR_HASH, 1, MODEL.upper(),
                                       rs.LYRICS_MODEL_REVISION, "bf16", 1, 3,
                                       FEATURES_HASH.upper(), 2)
    assert payload == (
        f"sautium-record:v1:lyrics_vector:{AUTHOR}:{TRACK.lower()}:{VECTOR_HASH}:1:{MODEL}:"
        f"{rs.LYRICS_MODEL_REVISION}:bf16:1/3:{FEATURES_HASH}:2").encode()
    unknown = rs.lyrics_vector_payload(AUTHOR, TRACK, VECTOR_HASH, 1, MODEL,
                                       rs.LYRICS_MODEL_REVISION, None, 0, 1, FEATURES_HASH, 1)
    assert b":-:0/1:" in unknown


@pytest.mark.parametrize("field, value", [
    ("text_sha256_hex", "CD" * 32),            # the hash is stored and compared in one spelling
    ("text_sha256_hex", "cd" * 31),
    ("precision", "int8"),
    ("chunk_index", 3),
    ("chunks", 4),
    ("chunks", 0),
    ("terms_version", 0),
])
def test_a_lyric_record_this_format_cannot_express_is_refused(field, value):
    fields = dict(author_pubkey_hex=AUTHOR, track_uuid=TRACK, text_sha256_hex=VECTOR_HASH,
                  text_rule=1, model_uuid=MODEL, model_revision=rs.LYRICS_MODEL_REVISION,
                  precision="fp32", chunk_index=0, chunks=3, vector_hash_hex=FEATURES_HASH,
                  terms_version=1)
    fields[field] = value
    with pytest.raises(ValueError):
        rs.lyrics_vector_payload(**fields)


def test_a_lyric_vector_packs_as_half_precision_and_back_exactly():
    values = [0.1, -0.25, 1.0, 0.0001]
    raw = rs.halfvec_to_bytes(values)
    assert len(raw) == 2 * len(values)
    halves = rs.halfvec_from_bytes(raw)
    assert rs.halfvec_to_bytes(halves) == raw and halves[1] == -0.25


@pytest.mark.parametrize("copy", [rs, launcher_mirror])
def test_a_vectors_text_reads_back_to_the_bytes_it_was_printed_from(copy):
    """pgvector prints a half or a float32 as its float32's shortest decimal,
    a negative zero as "-0" (pgvector 0.8.7, read 2026-12-15): each reads back
    to the bytes it was printed from, sign and all — a JSON reader takes
    "-0" for the integer 0, and lyric sets holding one were served as +0
    under seals over -0 (B-463)."""
    # '[-0,0,-5.9604645e-08,5.9604645e-08,-0.5,65504,0.0001,-1,-1e-9]'::halfvec
    text = "[-0,0,-5.9604645e-08,5.9604645e-08,-0.5,65504,0.000100016594,-1,-0]"
    halves = [-0.0, 0.0, -(2.0 ** -24), 2.0 ** -24, -0.5, 65504.0, 0.0001, -1.0, -1e-9]
    assert copy.halfvec_to_bytes(copy.vector_text_values(text)) == copy.halfvec_to_bytes(halves)
    assert copy.halfvec_to_bytes(copy.vector_text_values(text))[:2] == b"\x00\x80"
    floats = copy.vector_from_bytes(copy.vector_to_bytes([-0.0, 1e-45, -3.4028235e38, 0.1]))
    printed = "[-0,1e-45,-3.4028235e+38,0.1]"         # the same floats as a vector
    assert copy.vector_to_bytes(copy.vector_text_values(printed)) == copy.vector_to_bytes(floats)


def test_the_lyric_model_is_the_pinned_one():
    """The model a lyric vector is of, at the revision this build loads, by
    the id the backend gives its name; the chunk cap is the step's own."""
    import model_cache
    import uuid_utils
    from lyrics_embeddings import MAX_CHUNKS_PER_TRACK
    assert model_cache.HUB_REVISIONS[rs.LYRICS_MODEL_NAME] == rs.LYRICS_MODEL_REVISION
    assert str(uuid_utils.embedding_model_uuid(rs.LYRICS_MODEL_NAME)) == rs.LYRICS_MODEL_UUID
    assert MAX_CHUNKS_PER_TRACK == rs.LYRICS_MAX_CHUNKS


def test_the_segment_model_is_the_pinned_one():
    """The one model a segment is of (B-467): the CLAP this build loads, by
    the id the backend gives its name — a release that moves it moves
    sync_client.GATE_REV too (tests/p2p/test_sync_refusals_db.py)."""
    import model_cache
    import uuid_utils
    from config import Settings
    assert Settings.model_fields["embedding_model"].default == rs.SEGMENT_MODEL_NAME
    assert rs.SEGMENT_MODEL_NAME in model_cache.HUB_REVISIONS
    assert str(uuid_utils.embedding_model_uuid(rs.SEGMENT_MODEL_NAME)) == rs.SEGMENT_MODEL_UUID


def test_the_features_blob_is_the_nine_fields_in_their_order():
    assert rs.FEATURE_ORDER == ["bpm", "key", "mode", "key_confidence", "energy", "energy_db",
                                "brightness", "dynamic_range_db", "zero_crossing_rate"]
    row = {"bpm": 120.5, "key": "A", "mode": "minor", "key_confidence": 0.81,
           "energy": 0.25, "energy_db": -14.2, "brightness": 0.1234,
           "dynamic_range_db": 11.0, "zero_crossing_rate": 0.051234,
           # what v3 hashed besides: no part of a v4 record
           "danceability": 0.7, "moods": {"calm": 0.4}, "instruments": {"piano": 0.6}}
    assert rs.canonical_features_blob(row) == (
        b"120.5|A|minor|0.81|0.25|-14.2|0.1234|11.0|0.051234")


def test_the_instruments_blob_is_the_map_as_sorted_compact_json():
    scores = {"piano": 0.62, "drum kit": 0.45, "violin, fiddle": 0.011}
    blob = rs.canonical_instruments_blob(scores)
    assert blob == b'{"drum kit":0.45,"piano":0.62,"violin, fiddle":0.011}'
    # the JSONB round trip a stored row takes: the same bytes
    assert rs.canonical_instruments_blob(json.loads(json.dumps(scores))) == blob
    assert rs.canonical_instruments_blob({}) == b"{}"
    for not_a_map in (None, [], "piano", [["piano", 0.6]]):
        with pytest.raises(ValueError):
            rs.canonical_instruments_blob(not_a_map)


@pytest.mark.parametrize("bad", [None, "", "a:b", "a\\b", "with space", "fp\n"])
def test_chromaprint_is_required_and_in_alphabet(bad):
    with pytest.raises(ValueError):
        rs.segment_payload(AUTHOR, TRACK, bad, 189, MODEL, 0, VECTOR_HASH)
    with pytest.raises(ValueError):
        rs.features_payload(AUTHOR, TRACK, bad, 189, 2, FEATURES_HASH)
    with pytest.raises(ValueError):
        rs.instruments_payload(AUTHOR, TRACK, bad, 189, 2, INSTRUMENTS_HASH)


def test_a_binding_is_v3_with_its_methodology_and_the_only_enrichment_kind():
    assert rs.ENRICHMENT_KINDS == ("track_mbid",)
    payload = rs.enrichment_payload(AUTHOR, "track_mbid", TRACK, "",
                                    FEATURES_HASH, "2026-09-18T10:00:00Z")
    assert payload.startswith(b"sautium-record:v3:track_mbid:")
    # the matcher's methodology is inside the hashed fields: a stale binding
    # cannot pass for a newer one
    one = {"recording_mbid": TRACK, "confidence": "positional", "matcher_version": 1}
    assert rs.canonical_enrichment_blob("track_mbid", one) != rs.canonical_enrichment_blob(
        "track_mbid", {**one, "matcher_version": 2})
    # The Last.fm kinds left the grammar 2026-09-19 — node-local, never sealed;
    # the album layer's 2026-12-08 (CARRY-BY-ID-1) — MusicBrainz's, unsealed.
    for kind, source in (("artist_bio", "lastfm"), ("album", ""), ("album_track", "")):
        with pytest.raises(ValueError):
            rs.enrichment_payload(AUTHOR, kind, TRACK, source,
                                  FEATURES_HASH, "2026-09-18T10:00:00Z")


def test_sign_verify_round_trip_across_copies():
    key = Ed25519PrivateKey.generate()
    author = key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw).hex()
    payload = rs.segment_payload(author, TRACK, FINGERPRINT, 189, MODEL, 3, VECTOR_HASH)
    signature = rs.sign(payload, key)
    assert rs.verify(payload, signature, author)
    assert launcher_mirror.verify(payload, signature, author)
    assert not rs.verify(payload + b"x", signature, author)


def test_a_v3_features_seal_does_not_verify_as_v4():
    """No compatibility with the old format: the bytes a v3 author signed
    are not the bytes any v4 verifier rebuilds."""
    key = Ed25519PrivateKey.generate()
    author = key.public_key().public_bytes_raw().hex()
    v4 = rs.features_payload(author, TRACK, FINGERPRINT, 189, 2, FEATURES_HASH)
    v3 = v4.replace(b":v4:features:", b":v3:features:")
    assert not rs.verify(v4, rs.sign(v3, key), author)
    assert hashlib.blake2b(v3).digest() != hashlib.blake2b(v4).digest()
