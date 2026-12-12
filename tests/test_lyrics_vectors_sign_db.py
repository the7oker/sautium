"""A node's own lyric vectors are sealed on the segments' path (LYRICS-VEC-1,
backend/sign_audio.py), on a real PostgreSQL built from the migrations —
skipped without a cluster: signed only once its owner accepted the terms,
naming that version; only a vector of a text the public source gave, with
its hash; the seal a peer's gate rebuilds from what the holder serves; the
guard sheds it when the vector or its key changes; the migration's step
gives the vectors made before the hash was kept their text's hash."""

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
from tests.p2p.sealed_records import TERMS_TEXT, lyric_vector, pub  # noqa: E402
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


def _own_set(cur, track, *, source="lrclib", sha="cd" * 32, chunks=2) -> None:
    cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'sung')", (track,))
    for i in range(chunks):
        cur.execute("""INSERT INTO lyrics_embeddings (track_id, model_id, vector, chunk_index, chunks,
                                                      text_source, text_sha256, text_rule, precision)
                       VALUES (%s, %s, %s::halfvec, %s, %s, %s, %s, 1, 'bf16')""",
                    (track, rs.LYRICS_MODEL_UUID,
                     "[" + ",".join(map(repr, lyric_vector(i + 1))) + "]", i, chunks, source, sha))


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
