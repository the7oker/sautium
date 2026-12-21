"""Lyric vectors travel sealed, without their text (LYRICS-VEC-1,
desktop/p2p/sync_queries.py, desktop/sync_client.py), on a real PostgreSQL
built from the migrations — skipped without a cluster: a holder serves a
sealed set of a terms version no newer than the asker's, only once its own
owner accepted the terms, and nothing of the text; the importer's gate
refuses a set it cannot take whole; what a node holds is replaced only by
the precedence (first-hand never, the master's over another's, an author's
newer over its own older); the walk's gap set names a track with no lyric
set only for a node that searches lyrics."""

import base64
import json
import sys
import uuid
from pathlib import Path

import psycopg2
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

REPO = Path(__file__).resolve().parents[2]
for p in (REPO, REPO / "backend"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from desktop import sync_client  # noqa: E402
from desktop.p2p import record_sig as rs  # noqa: E402
from desktop.p2p import sync_queries, terms  # noqa: E402
from tests.p2p.sealed_records import (ISSUER, LYRIC_TEXT, TERMS_TEXT, hold_lyric_set,  # noqa: E402
                                      lyric_set, pub, seal_track)

TRACK = str(uuid.UUID(int=1101))
SECOND = str(uuid.UUID(int=1102))
AUTHOR, OTHER, MASTER = (Ed25519PrivateKey.generate() for _ in range(3))
TEXT = "the words of a song nobody here reads"


@pytest.fixture
def conn(scratch_dsn, monkeypatch):
    monkeypatch.setattr(terms, "TEXTS", {1: TERMS_TEXT, 2: "12" * 32})
    monkeypatch.setattr(sync_client, "MASTER_PUBKEY_HEX", pub(MASTER))
    monkeypatch.setattr(sync_client, "TRUSTED_AUTHORITIES", [ISSUER])
    c = psycopg2.connect(scratch_dsn)
    c.autocommit = True
    with c.cursor() as cur:
        cur.execute("TRUNCATE tracks, artists, embedding_models, signing_batches, terms_accepted CASCADE")
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'sung'), (%s, 'sung too')",
                    (TRACK, SECOND))
    yield c
    c.close()


def _accept(conn, version=1, text=TERMS_TEXT):
    with conn.cursor() as cur:
        cur.execute("INSERT INTO terms_accepted (version, text_sha256) VALUES (%s, %s)",
                    (version, text))


def _held(conn, track=TRACK):
    with conn.cursor() as cur:
        cur.execute("""SELECT author_pubkey, imported, count(*) FROM lyrics_embeddings
                        WHERE track_id = %s GROUP BY 1, 2""", (track,))
        return cur.fetchall()


def _import(scratch_dsn, items, batches) -> int:
    client = sync_client.SyncClient(None, scratch_dsn)
    try:
        return client._import_items("lyrics", {"items": items, "batches": batches})
    finally:
        client._close_conn()


# -- what a holder serves ---------------------------------------------------------

def test_a_holder_serves_a_sealed_set_and_nothing_of_its_text(conn):
    item, batches = lyric_set(AUTHOR, TRACK, chunks=2)
    with conn.cursor() as cur:
        hold_lyric_set(cur, item, batches, first_hand=True)
        cur.execute("INSERT INTO track_lyrics (track_id, source, plain_lyrics) VALUES (%s, 'lrclib', %s)",
                    (TRACK, TEXT))
    assert sync_queries.pull_lyrics_vectors(conn, [TRACK], terms_version=1)["items"] == []
    assert sync_queries.get_inventory(conn, [TRACK])["lyrics"] == []
    _accept(conn)
    answer = sync_queries.pull_lyrics_vectors(conn, [TRACK], terms_version=1)
    [served] = answer["items"]
    assert set(served) == {"track_uuid", "author_pubkey", "model_uuid", "text_sha256", "text_rule",
                           "precision", "chunks", "terms_version", "vectors"}
    assert [set(v) for v in served["vectors"]] == [{"i", "v", "signature", "batch_root", "proof"}] * 2
    assert [v["v"] for v in served["vectors"]] == [v["v"] for v in item["vectors"]]
    wire = json.dumps(answer)
    assert "words" not in wire and "lrclib" not in wire
    [row] = sync_queries.get_inventory(conn, [TRACK])["lyrics"]
    assert row[:2] == [TRACK, pub(AUTHOR)] and row[3] == 1
    # an asker with no statement that checked out, none
    assert sync_queries.pull_lyrics_vectors(conn, [TRACK])["items"] == []


def test_a_set_sealed_under_newer_terms_than_the_askers_is_not_served(conn):
    item, batches = lyric_set(AUTHOR, TRACK, terms_version=2)
    with conn.cursor() as cur:
        hold_lyric_set(cur, item, batches, first_hand=True)
    _accept(conn, 1)
    _accept(conn, 2, "12" * 32)
    assert sync_queries.pull_lyrics_vectors(conn, [TRACK], terms_version=1)["items"] == []
    assert len(sync_queries.pull_lyrics_vectors(conn, [TRACK], terms_version=2)["items"]) == 1


def test_an_unsealed_or_partial_set_is_not_served(conn):
    item, batches = lyric_set(AUTHOR, TRACK, chunks=2)
    with conn.cursor() as cur:
        hold_lyric_set(cur, item, batches, first_hand=True)
        cur.execute("DELETE FROM lyrics_embeddings WHERE chunk_index = 1")
    _accept(conn)
    assert sync_queries.pull_lyrics_vectors(conn, [TRACK], terms_version=1)["items"] == []


# -- the importer's gate ----------------------------------------------------------

def test_a_sealed_set_is_taken_whole(conn, scratch_dsn):
    _accept(conn)
    item, batches = lyric_set(AUTHOR, TRACK, chunks=3)
    assert _import(scratch_dsn, [item], batches) == 1
    assert _held(conn) == [(pub(AUTHOR), True, 3)]
    with conn.cursor() as cur:
        cur.execute("""SELECT DISTINCT text_source, text_sha256, terms_version, chunks
                         FROM lyrics_embeddings""")
        assert cur.fetchall() == [("lrclib", LYRIC_TEXT, 1, 3)]
    # served on as it came: an imported set holds its author's seal
    assert sync_queries.pull_lyrics_vectors(conn, [TRACK], terms_version=1)["items"][0]["vectors"] \
        == [{**v, "proof": v["proof"]} for v in item["vectors"]]


def test_nothing_is_taken_before_this_nodes_owner_accepted(conn, scratch_dsn):
    item, batches = lyric_set(AUTHOR, TRACK)
    assert _import(scratch_dsn, [item], batches) == 0
    assert _held(conn) == []


def _tampered_vector(item):
    raw = bytearray(base64.b64decode(item["vectors"][0]["v"]))
    raw[0] ^= 1
    item["vectors"][0]["v"] = base64.b64encode(bytes(raw)).decode()


def _off_the_sphere(item):
    values = [x * 2 for x in rs.halfvec_from_bytes(base64.b64decode(item["vectors"][0]["v"]))]
    item["vectors"][0]["v"] = base64.b64encode(rs.halfvec_to_bytes(values)).decode()


@pytest.mark.parametrize("why, spoil", [
    ("another model", lambda it: it.update(model_uuid=str(uuid.uuid4()))),
    ("no text hash", lambda it: it.update(text_sha256="the text itself")),
    ("another text rule", lambda it: it.update(text_rule=2)),
    ("an unnamed precision", lambda it: it.update(precision="int8")),
    ("a chunk missing", lambda it: it["vectors"].pop()),
    ("a chunk twice", lambda it: it["vectors"].__setitem__(1, it["vectors"][0])),
    ("more chunks than a set holds", lambda it: it.update(chunks=4)),
    ("terms newer than accepted", lambda it: it.update(terms_version=2)),
    ("another dimension", lambda it: it["vectors"][0].update(v=base64.b64encode(b"\0" * 1024).decode())),
    ("a vector not its seal's", _tampered_vector),
    ("off the unit sphere", _off_the_sphere),
    ("a seal of another author", lambda it: it.update(author_pubkey=pub(OTHER))),
    ("a text key smuggled in a field", lambda it: it.update(text_sha256=LYRIC_TEXT.upper())),
    ("a signature spaced as hex", lambda it: it["vectors"][0].update(
        signature=" ".join(it["vectors"][0]["signature"][i:i + 2] for i in range(0, 128, 2)))),
])
def test_the_gate_refuses_a_set_it_cannot_take_whole(conn, scratch_dsn, why, spoil):
    _accept(conn)
    item, batches = lyric_set(AUTHOR, TRACK, chunks=2)
    spoil(item)
    assert _import(scratch_dsn, [item], batches) == 0, why
    assert _held(conn) == []


def test_a_set_whose_timestamp_is_no_trusted_authoritys_is_refused(conn, scratch_dsn):
    _accept(conn)
    item, batches = lyric_set(AUTHOR, TRACK)
    for b in batches.values():
        b["authority"] = "untrusted"
    assert _import(scratch_dsn, [item], batches) == 0


# -- precedence -------------------------------------------------------------------

def test_a_first_hand_set_is_never_replaced(conn, scratch_dsn):
    _accept(conn)
    own, own_batches = lyric_set(AUTHOR, TRACK, seed=1)
    with conn.cursor() as cur:
        hold_lyric_set(cur, own, own_batches, first_hand=True)
    master, batches = lyric_set(MASTER, TRACK, seed=2, stamped_at="2026-12-01T00:00:00Z")
    assert _import(scratch_dsn, [master], batches) == 0
    assert _held(conn) == [(pub(AUTHOR), False, 1)]


def test_the_masters_set_replaces_another_authors_and_no_one_elses_does(conn, scratch_dsn):
    _accept(conn)
    first, batches = lyric_set(AUTHOR, TRACK, seed=1)
    assert _import(scratch_dsn, [first], batches) == 1
    later, batches = lyric_set(OTHER, TRACK, seed=2, stamped_at="2026-12-01T00:00:00Z")
    assert _import(scratch_dsn, [later], batches) == 0                 # the first kept stays
    master, batches = lyric_set(MASTER, TRACK, seed=3, chunks=2)
    assert _import(scratch_dsn, [master], batches) == 1
    assert _held(conn) == [(pub(MASTER), True, 2)]
    again, batches = lyric_set(AUTHOR, TRACK, seed=4, stamped_at="2026-12-02T00:00:00Z")
    assert _import(scratch_dsn, [again], batches) == 0


def test_an_authors_newer_set_replaces_its_own_older_one(conn, scratch_dsn):
    _accept(conn)
    old, batches = lyric_set(AUTHOR, TRACK, seed=1, chunks=2)
    assert _import(scratch_dsn, [old], batches) == 1
    same, batches = lyric_set(AUTHOR, TRACK, seed=1, chunks=2)        # its own stamp again
    assert _import(scratch_dsn, [same], batches) == 0
    newer, batches = lyric_set(AUTHOR, TRACK, seed=5, text_sha256="ef" * 32,
                               stamped_at="2026-12-01T00:00:00Z")
    assert _import(scratch_dsn, [newer], batches) == 1
    assert _held(conn) == [(pub(AUTHOR), True, 1)]
    with conn.cursor() as cur:
        cur.execute("SELECT DISTINCT text_sha256 FROM lyrics_embeddings")
        assert cur.fetchall() == [("ef" * 32,)]


def test_one_answer_naming_a_track_twice_keeps_one_set(conn, scratch_dsn):
    _accept(conn)
    a, batches_a = lyric_set(AUTHOR, TRACK, seed=1)
    m, batches_m = lyric_set(MASTER, TRACK, seed=2)
    assert _import(scratch_dsn, [a, m], {**batches_a, **batches_m}) == 1
    assert _held(conn) == [(pub(MASTER), True, 1)]


def test_the_plan_asks_only_for_the_sets_it_would_keep(conn, scratch_dsn):
    _accept(conn)
    held, batches = lyric_set(AUTHOR, TRACK, seed=1)
    assert _import(scratch_dsn, [held], batches) == 1
    client = sync_client.SyncClient(None, scratch_dsn)
    try:
        offered = [[TRACK, pub(OTHER), 1_800_000_000, 1],          # another author's: kept stays
                   [SECOND, pub(OTHER), 1_800_000_000, 2],         # newer terms than accepted
                   [SECOND, "not a key", 1, 1]]
        assert client._needed_lyrics(offered) == []
        assert client._needed_lyrics([[TRACK, pub(MASTER), 1, 1], [SECOND, pub(OTHER), 1, 1]]) \
            == [TRACK, SECOND]
    finally:
        client._close_conn()


@pytest.mark.parametrize("held, author, at, replaces", [
    (None, "a", 1, True),
    ((True, "m", 1), "m", 2, False),                 # first-hand
    ((False, "a", 5), "a", 6, True),                 # the author's newer
    ((False, "a", 5), "a", 5, False),
    ((False, "a", None), "a", 1, True),              # its seal shed: no set held
    ((False, "a", 5), "b", 9, False),                # the first kept stays
    ((False, "a", 5), "m", 1, True),                 # the master's
    ((False, "m", 5), "b", 9, False),
])
def test_lyric_set_precedence(monkeypatch, held, author, at, replaces):
    monkeypatch.setattr(sync_client, "MASTER_PUBKEY_HEX", "m")
    assert sync_client.lyric_set_replaces(held, author, at) is replaces


# -- the walk's gap set -----------------------------------------------------------

def test_a_track_with_no_lyric_set_is_a_gap_only_for_a_node_that_searches_lyrics(conn):
    """A track whose analysis is all held is no gap — until the walk pulls
    lyric vectors and it holds none; a set of its own or a sealed peer's
    closes it again."""
    model = rs.SEGMENT_MODEL_UUID
    artist = str(uuid.uuid4())
    with conn.cursor() as cur:
        cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, %s, 512)",
                    (model, rs.SEGMENT_MODEL_NAME))
        cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'sung by')", (artist,))
        cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')",
                    (TRACK, artist))
        seal_track(cur, AUTHOR, TRACK, model, recording=str(uuid.uuid4()), first_hand=True,
                   instruments={"piano": 0.5})

    def gaps(lyrics):
        return {r["track"] for r in sync_queries.db_query(conn, sync_queries.gap_tracks_sql(True, lyrics))}
    assert TRACK not in gaps(False)
    assert TRACK in gaps(True)
    item, batches = lyric_set(OTHER, TRACK)
    with conn.cursor() as cur:
        hold_lyric_set(cur, item, batches)
    assert TRACK not in gaps(True)
    _accept(conn)
    assert sync_queries.pulls_lyrics(conn, True) and not sync_queries.pulls_lyrics(conn, False)
    with conn.cursor() as cur:
        cur.execute("DELETE FROM terms_accepted")
    assert not sync_queries.pulls_lyrics(conn, True)


def test_the_lyrics_source_is_served_by_its_hnsw_index(conn):
    discovery_engine = pytest.importorskip("discovery_engine")
    [src] = discovery_engine.TOOLS["lyrics"].sources
    assert src.knn and "halfvec(1024)" in src.knn
    item, batches = lyric_set(AUTHOR, TRACK)
    with conn.cursor() as cur:
        hold_lyric_set(cur, item, batches, first_hand=True)
        cur.execute("BEGIN")
        cur.execute("SET LOCAL enable_seqscan = off")
        q = "[" + ",".join(["0.03125"] * 1024) + "]"
        cur.execute(f"EXPLAIN SELECT * FROM lyrics_embeddings le ORDER BY "
                    f"{src.knn.replace(':qlyr', '%s')} LIMIT 1000", (q,))
        plan = "\n".join(r[0] for r in cur.fetchall())
        cur.execute("ROLLBACK")
    assert "idx_lyrics_embeddings_vector" in plan
