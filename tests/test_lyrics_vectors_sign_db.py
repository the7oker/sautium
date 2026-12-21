"""A node's own lyric vectors are sealed on the segments' path (LYRICS-VEC-1,
backend/sign_audio.py), on a real PostgreSQL built from the migrations —
skipped without a cluster: signed only once its owner accepted the terms,
naming that version; only a vector of a text the public source gave, with
its hash; the seal a peer's gate rebuilds from what the holder serves —
a negative zero too, which every importer refused until LYRIC-SEALS-1
(B-463), and on another node's database, which relays it whole; the guard
sheds it when the vector or its key changes; the migration's step gives the
vectors made before the hash was kept their text's hash."""

import base64
import math
import random
import struct
import sys
import uuid
from pathlib import Path
from urllib.parse import urlparse

import pytest

psycopg2 = pytest.importorskip("psycopg2")
import psycopg2.extras  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
for p in (REPO, REPO / "backend"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

from desktop import sync_client  # noqa: E402
from desktop.p2p import record_sig as rs  # noqa: E402
from desktop.p2p import sync_queries, terms  # noqa: E402
from tests.p2p.sealed_records import (TERMS_TEXT, hold_lyric_set, lyric_set,  # noqa: E402
                                      lyric_vector, pub, seal_track)
from tests.p2p.test_witness import AUTHORITY, ISSUER  # noqa: E402

NODE = Ed25519PrivateKey.generate()
TEXT = "a line sung twice\na line sung twice"


@pytest.fixture
def conn(scratch_dsn, monkeypatch):
    sign_audio = pytest.importorskip("sign_audio")
    from config import settings
    url = urlparse(scratch_dsn)
    for key, value in dict(postgres_host=url.hostname, postgres_port=url.port,
                           postgres_user=url.username, postgres_password=url.password,
                           postgres_db=url.path.lstrip("/")).items():
        monkeypatch.setattr(settings, key, value)
    monkeypatch.setattr(terms, "TEXTS", {1: TERMS_TEXT})
    monkeypatch.setattr(sign_audio, "_signer", lambda: (NODE, pub(NODE)))
    monkeypatch.setattr(sync_client, "TRUSTED_AUTHORITIES", [ISSUER])
    import birth_authority
    monkeypatch.setattr(birth_authority, "TRUSTED_AUTHORITIES", [ISSUER])

    def stamp(root, key, author):
        date, ip_hash = "2026-12-12T10:00:00Z", str(uuid.uuid4())
        return {"root": root, "date": date, "ip_hash": ip_hash, "authority": ISSUER, "v": 2,
                "sig": AUTHORITY.sign(rs.timestamp_payload(root, date, ip_hash)).hex(),
                "not_before": None}
    monkeypatch.setattr(sign_audio, "_timestamp_root", stamp)
    c = psycopg2.connect(scratch_dsn)
    c.autocommit = True
    with c.cursor() as cur:
        cur.execute("TRUNCATE tracks, embedding_models, signing_batches, terms_accepted CASCADE")
        cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, %s, 1024)",
                    (rs.LYRICS_MODEL_UUID, rs.LYRICS_MODEL_NAME))
    yield c
    c.close()


@pytest.fixture(scope="module")
def peer_dsn(scratch_dsn):
    """Another node's own database: the one that imports what the module's
    serves (tests/test_two_node_sync.py's launcher_dsn)."""
    from desktop import db_init
    from tests.conftest import PG, _recreate
    name = "sautium_test_lyrics_vectors_sign_peer"
    assert _recreate(name, create=True)
    c = psycopg2.connect(dbname=name, **PG)
    db_init.apply_migrations(c)
    c.commit()
    c.close()
    yield f"postgresql://{PG['user']}:{PG['password']}@{PG['host']}:{PG['port']}/{name}"
    _recreate(name, create=False)


def _own_set(cur, track, *, source="lrclib", sha="cd" * 32, chunks=2) -> None:
    cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'sung')", (track,))
    for i in range(chunks):
        cur.execute("""INSERT INTO lyrics_embeddings (track_id, model_id, vector, chunk_index, chunks,
                                                      text_source, text_sha256, text_rule, precision)
                       VALUES (%s, %s, %s::halfvec, %s, %s, %s, %s, 1, 'bf16')""",
                    (track, rs.LYRICS_MODEL_UUID,
                     "[" + ",".join(map(repr, lyric_vector(i + 1))) + "]", i, chunks, source, sha))


# The values a half keeps apart from what a float32 holds: one that rounds to
# -0 (pgvector prints it "-0") and one to +0, an exact -0, a negative and a
# positive subnormal, ties at half the least subnormal either side.
EDGES = [-1e-9, 1e-9, -0.0, -3e-8, 6e-8, 2.0 ** -25, -(2.0 ** -25)]


def _encoded(seed: int) -> list:
    """A lyric chunk's vector as the encoder hands it over: float32 values of
    a unit vector, about N(0, 1/1024) each as BGE-M3's are, and EDGES among
    them."""
    rng = random.Random(seed)
    values = EDGES + [rng.gauss(0, 1 / 32) for _ in range(rs.LYRICS_DIM - len(EDGES))]
    norm = math.sqrt(sum(x * x for x in values))
    return list(struct.unpack(f"<{rs.LYRICS_DIM}f",
                              struct.pack(f"<{rs.LYRICS_DIM}f", *(x / norm for x in values))))


def _encoded_sets(scratch_dsn, tracks: dict) -> None:
    """Each of `tracks` ({chunks: track}) holding a set of that many chunks,
    written as this node's lyrics pass writes one
    (lyrics_embeddings.save_lyric_vectors)."""
    import database
    from lyrics_embeddings import save_lyric_vectors
    from sqlalchemy.orm import sessionmaker
    engine = database.make_engine(scratch_dsn)
    db = sessionmaker(bind=engine)()
    try:
        rows = [(track, "lrclib", "cd" * 32, i, chunks, _encoded(chunks * 10 + i))
                for chunks, track in tracks.items() for i in range(chunks)]
        assert save_lyric_vectors(db, rs.LYRICS_MODEL_UUID, "fp32", rows)["chunks"] == len(rows)
        db.commit()
    finally:
        db.close()
        engine.dispose()


def _taken(dsn, answer) -> int:
    client = sync_client.SyncClient(None, dsn)
    try:
        return client._import_items("lyrics", answer)
    finally:
        client._close_conn()


def _seal(scratch_dsn) -> int:
    import sign_audio
    stage = psycopg2.connect(scratch_dsn, cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        signed = sign_audio.sign(stage).signed
        sign_audio.stamp(stage)
        return signed
    finally:
        stage.close()


def test_nothing_is_signed_before_the_owner_accepted_the_terms(conn, scratch_dsn):
    track = str(uuid.uuid4())
    with conn.cursor() as cur:
        _own_set(cur, track)
    assert _seal(scratch_dsn) == 0
    with conn.cursor() as cur:
        cur.execute("INSERT INTO terms_accepted (version, text_sha256) VALUES (1, %s)", (TERMS_TEXT,))
    assert _seal(scratch_dsn) == 2
    with conn.cursor() as cur:
        cur.execute("SELECT DISTINCT terms_version, author_pubkey FROM lyrics_embeddings "
                    "WHERE batch_root IS NOT NULL")
        assert cur.fetchall() == [(1, pub(NODE))]


def test_a_sealed_own_set_is_served_and_a_peers_gate_takes_it(conn, scratch_dsn):
    import sign_audio
    track, unsourced = str(uuid.uuid4()), str(uuid.uuid4())
    with conn.cursor() as cur:
        cur.execute("INSERT INTO terms_accepted (version, text_sha256) VALUES (1, %s)", (TERMS_TEXT,))
        _own_set(cur, track)
        _own_set(cur, unsourced, source=None, sha=None)       # its text gone before the hash
    assert _seal(scratch_dsn) == 2
    answer = sync_queries.pull_lyrics_vectors(conn, [track, unsourced], terms_version=1)
    [item] = answer["items"]
    assert item["precision"] == "bf16" and item["chunks"] == 2
    ok = sync_client.SyncClient._batch_verifier(answer["batches"])
    assert sync_client._lyric_set_refused(item, 1, ok) is None
    assert sign_audio.verify_all()
    # the vector changed under its seal: the guard sheds it
    with conn.cursor() as cur:
        cur.execute("UPDATE lyrics_embeddings SET vector = %s::halfvec WHERE track_id = %s "
                    "AND chunk_index = 0", ("[" + ",".join(map(repr, lyric_vector(9))) + "]", track))
        cur.execute("SELECT count(*) FROM lyrics_embeddings WHERE track_id = %s "
                    "AND signature IS NULL", (track,))
        assert cur.fetchone() == (1,)
    assert sync_queries.pull_lyrics_vectors(conn, [track], terms_version=1)["items"] == []


def test_a_set_holding_a_negative_zero_is_served_as_sealed_and_relayed_by_the_node_that_took_it(
        conn, scratch_dsn, peer_dsn):
    """B-463 (LYRIC-SEALS-1): pgvector prints a negative zero as "-0"; the
    signer read it as -0.0, the serve path's JSON reader as the integer 0,
    so the bytes served were not the bytes sealed and every importer said
    "seal invalid" — about one BGE-M3 chunk in 2,600 holds a component that
    half precision rounds to -0. Sets of one, two and three chunks, written
    by the lyrics pass, sealed and stamped here, served by the real pull,
    land on another node's database, which serves them on to a third gate;
    the holder's own check took them all along. A second seal signs nothing,
    a second import takes nothing and changes no row."""
    import sign_audio
    tracks = {n: str(uuid.uuid4()) for n in (1, 2, 3)}
    peer = psycopg2.connect(peer_dsn)
    peer.autocommit = True
    with conn.cursor() as cur, peer.cursor() as pcur:
        pcur.execute("TRUNCATE tracks, embedding_models, signing_batches, terms_accepted CASCADE")
        for c in (cur, pcur):
            c.execute("INSERT INTO terms_accepted (version, text_sha256) VALUES (1, %s)", (TERMS_TEXT,))
            c.execute("INSERT INTO tracks (id, title) SELECT t, 'sung' FROM unnest(%s::uuid[]) t",
                      (list(tracks.values()),))
    _encoded_sets(scratch_dsn, tracks)
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM lyrics_embeddings WHERE vector::text LIKE '[-0,0,-0,%'")
        assert cur.fetchone() == (6,)                     # what the encoder's edges are stored as
    assert _seal(scratch_dsn) == 6
    assert sign_audio.verify_all()

    answer = sync_queries.pull_lyrics_vectors(conn, list(tracks.values()), terms_version=1)
    assert sorted(it["chunks"] for it in answer["items"]) == [1, 2, 3]
    assert {base64.b64decode(v["v"])[:4] for it in answer["items"] for v in it["vectors"]} == {
        b"\x00\x80\x00\x00"}                                # -0 served as -0, +0 as +0
    assert _taken(peer_dsn, answer) == 3
    with conn.cursor() as cur:
        cur.execute("SELECT track_id::text, chunk_index, halfvec_send(vector) FROM lyrics_embeddings")
        stored = {(t, i): struct.pack(f"<{rs.LYRICS_DIM}e", *struct.unpack(
            f">{rs.LYRICS_DIM}e", bytes(sent)[4:])) for t, i, sent in cur.fetchall()}
    assert {(it["track_uuid"], v["i"]): base64.b64decode(v["v"])
            for it in answer["items"] for v in it["vectors"]} == stored    # the bytes held, to the bit

    relayed = sync_queries.pull_lyrics_vectors(peer, list(tracks.values()), terms_version=1)
    ok = sync_client.SyncClient._batch_verifier(relayed["batches"])
    assert [sync_client._lyric_set_refused(it, 1, ok) for it in relayed["items"]] == [None] * 3
    assert ({(it["track_uuid"], v["i"], v["v"]) for it in relayed["items"] for v in it["vectors"]}
            == {(it["track_uuid"], v["i"], v["v"]) for it in answer["items"] for v in it["vectors"]})

    with peer.cursor() as pcur:
        pcur.execute("SELECT id, xmin::text FROM lyrics_embeddings ORDER BY id")
        held = pcur.fetchall()
    assert _seal(scratch_dsn) == 0
    assert _taken(peer_dsn, answer) == 0
    with peer.cursor() as pcur:
        pcur.execute("SELECT id, xmin::text FROM lyrics_embeddings ORDER BY id")
        assert pcur.fetchall() == held and len(held) == 6
    peer.close()


# The seal guards as a node holds them before delta 128: 128's, the vectors
# compared as floats
def _guards_before_128(delta: str) -> str:
    older = delta
    for kind in ("vector", "halfvec"):
        for row in ("NEW", "OLD"):
            older = older.replace(f"{kind}_send({row}.vector)", f"{row}.vector")
    assert older != delta
    return older


@pytest.mark.parametrize("node", ["fresh", "updated"])
def test_a_zeros_sign_changed_under_its_seal_sheds_it(conn, node):
    """B-466 (SYNC-SEAL-2): a seal binds a vector's bytes, and pgvector's
    equality holds -0 = +0 — a guard comparing the floats kept the seal of a
    segment or a lyric chunk whose zero changed sign, over bytes it no longer
    covers: every importer would refuse it as "seal invalid", the holder's
    own check with it. Each guard compares the stored bytes since delta 128,
    on a fresh node (001 and every delta after it, 113's lyric guard among
    them) and on one that ran the files before 128 (twice: it is
    idempotent)."""
    import sign_audio
    track = str(uuid.uuid4())
    with conn.cursor() as cur:
        if node == "updated":
            delta = (REPO / "desktop" / "migrations" / "128_seal_guard_bytes.sql").read_text(
                encoding="utf-8")
            cur.execute(_guards_before_128(delta))
            for _ in range(2):
                cur.execute(delta)
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'sung')", (track,))
        cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, %s, 512)",
                    (rs.SEGMENT_MODEL_UUID, rs.SEGMENT_MODEL_NAME))
        seal_track(cur, NODE, track, rs.SEGMENT_MODEL_UUID, recording=str(uuid.uuid4()),
                   segments=2, negative_zero=True)
        hold_lyric_set(cur, *lyric_set(NODE, track, chunks=2, negative_zero=True))
    assert sign_audio.verify_all()
    shed = {}
    with conn.cursor() as cur:
        for table, kind, index in (("embedding_segments", "vector", "segment_index"),
                                   ("lyrics_embeddings", "halfvec", "chunk_index")):
            cur.execute(f"SELECT vector::text FROM {table} WHERE {index} = 0")
            [(held,)] = cur.fetchall()
            assert held.startswith("[-0,")
            flipped = "[0," + held[len("[-0,"):]
            cur.execute(f"SELECT %s::{kind} = %s::{kind}", (held, flipped))
            assert cur.fetchone() == (True,)                  # equal floats, other bytes
            cur.execute(f"UPDATE {table} SET vector = %s::{kind} WHERE {index} = 0", (flipped,))
            cur.execute(f"SELECT {index}, signature IS NULL, batch_root IS NULL FROM {table} "
                        f"ORDER BY {index}")
            shed[table] = cur.fetchall()
    assert shed == {table: [(0, True, True), (1, False, False)]
                    for table in ("embedding_segments", "lyrics_embeddings")}
    assert sign_audio.verify_all()                            # every seal left covers its bytes


def test_the_baseline_and_delta_128_hold_the_same_guards(conn):
    """001 alone holds the guards 128 makes, to the catalogue's text, and a
    second run of 128 changes nothing."""
    from tests.conftest import PG, _recreate
    guards = ("SELECT proname, pg_get_functiondef(oid) FROM pg_proc WHERE proname IN "
              "('seal_guard_embedding_segments', 'seal_guard_lyrics_embeddings') ORDER BY 1")
    name = "sautium_test_seal_guard_bytes_baseline"
    assert _recreate(name, create=True)
    try:
        baseline = psycopg2.connect(dbname=name, **PG)
        baseline.autocommit = True
        with baseline.cursor() as cur:
            cur.execute((REPO / "desktop" / "migrations" / "001_initial.sql").read_text(
                encoding="utf-8"))
            cur.execute(guards)
            alone = cur.fetchall()
        baseline.close()
    finally:
        _recreate(name, create=False)
    with conn.cursor() as cur:
        cur.execute(guards)
        with_deltas = cur.fetchall()
        cur.execute((REPO / "desktop" / "migrations" / "128_seal_guard_bytes.sql").read_text(
            encoding="utf-8"))
        cur.execute(guards)
        assert cur.fetchall() == with_deltas
    assert with_deltas == alone and len(alone) == 2
    assert all("_send(NEW.vector) IS DISTINCT FROM" in body for _name, body in alone)


def test_the_migration_step_gives_each_vector_its_texts_hash(conn, scratch_dsn):
    import db_migrate
    from lyrics_embeddings import text_sha256
    track = str(uuid.uuid4())
    with conn.cursor() as cur:
        _own_set(cur, track, source=None, sha=None, chunks=1)
        cur.execute("INSERT INTO track_lyrics (track_id, source, plain_lyrics) VALUES (%s, 'lrclib', %s)",
                    (track, TEXT))
    step = psycopg2.connect(scratch_dsn)
    try:
        assert db_migrate._lyrics_text_hashes(step) == 1
        assert db_migrate._lyrics_text_hashes(step) == 0          # a second run finds nothing
    finally:
        step.close()
    with conn.cursor() as cur:
        cur.execute("SELECT text_source, text_sha256 FROM lyrics_embeddings WHERE track_id = %s",
                    (track,))
        assert cur.fetchall() == [("lrclib", text_sha256(TEXT))]


def test_delta_113_brings_an_older_database_to_001s_and_runs_twice(conn):
    """A node that ran 001..112 holds lyrics_embeddings as vector(1024) with
    each chunk's text and none of the record's columns; 113 brings it to
    001's — halfvec, the set's size counted from its rows, the rule, the
    seal and its guard, the terms table — and a second run changes nothing."""
    track = str(uuid.uuid4())
    delta = (REPO / "desktop" / "migrations" / "113_lyrics_vectors.sql").read_text(encoding="utf-8")
    with conn.cursor() as cur:
        cur.execute("DROP TABLE lyrics_embeddings, terms_accepted")
        cur.execute("DROP FUNCTION seal_guard_lyrics_embeddings()")
        cur.execute("DROP TYPE lyrics_precision")
        cur.execute("""CREATE TABLE lyrics_embeddings (
                           id SERIAL PRIMARY KEY,
                           track_id UUID NOT NULL REFERENCES tracks(id) ON DELETE CASCADE ON UPDATE CASCADE,
                           model_id UUID NOT NULL REFERENCES embedding_models(id)
                               ON DELETE CASCADE ON UPDATE CASCADE,
                           vector vector(1024) NOT NULL,
                           chunk_index INTEGER NOT NULL DEFAULT 0,
                           chunk_text TEXT,
                           created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                           updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                           UNIQUE(track_id, model_id, chunk_index))""")
        cur.execute("CREATE INDEX idx_lyrics_embeddings_vector ON lyrics_embeddings "
                    "USING hnsw (vector vector_cosine_ops) WITH (m = 16, ef_construction = 64)")
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'sung')", (track,))
        for i in range(2):
            cur.execute("INSERT INTO lyrics_embeddings (track_id, model_id, vector, chunk_index, chunk_text) "
                        "VALUES (%s, %s, %s, %s, 'a line')",
                        (track, rs.LYRICS_MODEL_UUID, "[" + ",".join(["0.03125"] * 1024) + "]", i))
        for _ in range(2):
            cur.execute(delta)
        cur.execute("""SELECT column_name, udt_name, is_nullable, column_default
                         FROM information_schema.columns WHERE table_name = 'lyrics_embeddings'
                          AND column_name IN ('vector', 'chunks', 'text_rule', 'chunk_text', 'imported')
                        ORDER BY column_name""")
        assert cur.fetchall() == [("chunks", "int2", "NO", None), ("imported", "bool", "NO", "false"),
                                  ("text_rule", "int2", "NO", None), ("vector", "halfvec", "NO", None)]
        cur.execute("SELECT chunk_index, chunks, text_rule FROM lyrics_embeddings ORDER BY chunk_index")
        assert cur.fetchall() == [(0, 2, 1), (1, 2, 1)]
        cur.execute("SELECT indexdef FROM pg_indexes WHERE indexname = 'idx_lyrics_embeddings_vector'")
        assert "halfvec_cosine_ops" in cur.fetchone()[0]
        cur.execute("SELECT tgname FROM pg_trigger WHERE tgrelid = 'lyrics_embeddings'::regclass "
                    "AND NOT tgisinternal")
        assert cur.fetchall() == [("trg_lyrics_embeddings_seal_guard",)]
        cur.execute("SELECT count(*) FROM terms_accepted")
        assert cur.fetchone() == (0,)
