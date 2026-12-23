"""Who made a record, and joins by similarity (2026-11-10), on a real
PostgreSQL built from the migrations — the module's scratch database
(conftest.scratch_dsn), skipped without a cluster.

analysis_sources holds a row per declaration (the print and the duration a
seal binds), copy and origin, and nothing rewrites a row: this node's
registrations are first-hand, the sync import's rows imported, nothing turns
one into the other — so sign_audio, which signs by the flag, never signs
another author's record, whatever shed its seal — and a better copy is a row
of its own whose pass replaces the records at its save. The gate keys a
record by the declaration as its seal binds it, and drops a wrongly typed
item, never its batch. A track's rows of one material whose prints differ are grouped
(material_of, desktop/p2p/material.py's rule): the passes skip what the group
holds at a rank no lower, a stream the group holds higher is already held, a
returned file finds its analysis by the rule, the merge moves rows into the
target's groups. And "held" means first-hand or sealed: an imported record a
shed unsealed is a gap the author's sealed version fills.

Fingerprints are generated (tests/p2p/fingerprints.py); fpcalc and ffprobe
are stood in for where a registration would decode."""

import sys
import types
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
for p in (REPO, REPO / "backend"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

psycopg2 = pytest.importorskip("psycopg2")
import psycopg2.extras  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import database  # noqa: E402
import embeddings  # noqa: E402
import audio_analysis  # noqa: E402
import p2p_identity  # noqa: E402
import provenance  # noqa: E402
import sign_audio  # noqa: E402
from canon import identity  # noqa: E402
from desktop import sync_client  # noqa: E402
from desktop.p2p import material, sync_queries  # noqa: E402
from desktop.p2p import record_sig as rs  # noqa: E402
from tests.p2p.fingerprints import encode, flip, noise  # noqa: E402
from tests.p2p.sealed_records import pub, seal_track  # noqa: E402
from tests.p2p.test_witness import ISSUER  # noqa: E402

MODEL = rs.SEGMENT_MODEL_UUID
AUTHOR = Ed25519PrivateKey.generate()          # another node, whose records travel
NODE = Ed25519PrivateKey.generate()            # this node's own key
MIGRATION = REPO / "desktop" / "migrations" / "055_analysis_sources_per_origin.sql"

FP = encode(noise(950, 1))
NEAR = encode(flip(material.decode(FP), 0.01, 2))      # FP under another decoder
SPOOLED = "/spool/stream.audio"     # a spooled stream: fpcalc and ffprobe read it where it lies
NEARER = encode(flip(material.decode(FP), 0.005, 3))
OTHER = encode(noise(950, 4))                          # another material


@pytest.fixture
def conn(scratch_dsn, monkeypatch):
    engine = database.make_engine(scratch_dsn)
    monkeypatch.setattr(database, "SessionLocal",
                        sessionmaker(autocommit=False, autoflush=False, bind=engine))
    # the sonic pass's end folds copy twins (canon.content) through the pool
    # and the canon's own name of the session factory
    import psycopg2.pool
    import db_pool
    from canon import content
    pool = psycopg2.pool.ThreadedConnectionPool(1, 2, dsn=scratch_dsn)
    monkeypatch.setattr(db_pool, "_pool", pool)
    monkeypatch.setattr(content, "SessionLocal", database.SessionLocal)
    monkeypatch.setattr(sync_client, "TRUSTED_AUTHORITIES", [ISSUER])
    c = psycopg2.connect(scratch_dsn)
    c.autocommit = True
    with c.cursor() as cur:
        cur.execute("TRUNCATE tracks, albums, embedding_models, signing_batches, stream_providers "
                    "CASCADE")
        cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, %s, 512)",
                    (MODEL, rs.SEGMENT_MODEL_NAME))
        cur.execute("INSERT INTO stream_providers (id, name, lossless) VALUES "
                    "('lossless-test', 'A lossless provider', true), "
                    "('lossy-test', 'A lossy provider', false)")
    yield c
    c.close()
    pool.closeall()
    engine.dispose()


@pytest.fixture
def session(conn):
    s = database.SessionLocal()
    yield s
    s.rollback()
    s.close()


@pytest.fixture
def prints(monkeypatch):
    """What fpcalc would print for a path (a file's, or a stream's spooled file
    — then the one entry under "stream"), and what ffprobe would read of a
    stream."""
    printed = {}
    monkeypatch.setattr(provenance, "chromaprint_file", lambda path, *a: printed.get(
        "/music/" + path.rsplit("/", 1)[-1], printed.get("stream")))
    monkeypatch.setattr(provenance, "chromaprint_stream", lambda path: printed.get("stream"))
    monkeypatch.setattr(provenance, "_probe_audio", lambda path: (44100, 16, printed["stream_dur"]))
    return printed


def _track(cur, title="t") -> str:
    tid = str(uuid.uuid4())
    cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (tid, title))
    return tid


def _file(cur, track, path, bit_depth=16, lossless=True, duration=240, source=True) -> int:
    album = str(uuid.uuid4())
    cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'LP')", (album,))
    cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, %s) RETURNING id",
                (album, path.rsplit("/", 1)[0]))
    variant = cur.fetchone()[0]
    cur.execute("""INSERT INTO media_files (track_id, album_variant_id, file_path, bit_depth,
                                            sample_rate, is_lossless, duration_seconds,
                                            is_analysis_source)
                   VALUES (%s, %s, %s, %s, 44100, %s, %s, %s) RETURNING id""",
                (track, variant, path, bit_depth, lossless, duration, source))
    return cur.fetchone()[0]


def _register(session, conn, track, mfid):
    with conn.cursor() as cur:
        cur.execute("SELECT file_path, sample_rate, bit_depth, is_lossless, duration_seconds "
                    "FROM media_files WHERE id = %s", (mfid,))
        path, sr, bd, ll, dur = cur.fetchone()
    sid = provenance.get_or_create_local(session, track, mfid, path, sr, bd, ll, dur)
    session.commit()
    return sid


def _source(cur, track, fp, *, imported=False, duration=240, media_file=None, provider=None,
            material_of=None, lossless=True, bit_depth=16) -> int:
    cur.execute("""INSERT INTO analysis_sources (track_id, chromaprint, duration_seconds, imported,
                                                 media_file_id, provider_id, material_of,
                                                 is_lossless, bit_depth)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                (track, fp, duration, imported, media_file, provider, material_of,
                 lossless, None if imported else bit_depth))
    return cur.fetchone()[0]


def _embedding(cur, track, source) -> int:
    cur.execute("""INSERT INTO embeddings (track_id, model_id, vector, analysis_source_id,
                                           analysis_version)
                   VALUES (%s, %s, %s::vector, %s, 2) RETURNING id""",
                (track, MODEL, "[" + ",".join(["0.03"] * 512) + "]", source))
    eid = cur.fetchone()[0]
    cur.execute("INSERT INTO embedding_segments (embedding_id, segment_index, vector) "
                "VALUES (%s, 0, %s::vector)", (eid, "[" + ",".join(["0.03"] * 512) + "]"))
    return eid


def _rows(cur, track) -> list:
    cur.execute("""SELECT id, imported, material_of, media_file_id, provider_id, chromaprint
                     FROM analysis_sources WHERE track_id = %s ORDER BY id""", (track,))
    return cur.fetchall()


def _payloads(conn, track, fp, duration=240):
    """The author's sealed bundle and features for `track`, as a peer would
    serve them — built here, then taken away again so only the import puts
    anything on the track."""
    with conn.cursor() as cur:
        seal_track(cur, AUTHOR, track, MODEL, recording=str(uuid.uuid4()),
                   chromaprint=fp, duration=duration)
        segments = sync_queries.pull_segments(conn, [track])
        features = sync_queries.pull_audio_features(conn, [track])
        cur.execute("DELETE FROM track_mbids WHERE track_id = %s", (track,))
        cur.execute("DELETE FROM embeddings WHERE track_id = %s", (track,))
        cur.execute("DELETE FROM audio_features WHERE track_id = %s", (track,))
        cur.execute("DELETE FROM analysis_sources WHERE track_id = %s AND imported", (track,))
    return segments, features


def _import(scratch_dsn, category, payload) -> int:
    client = sync_client.SyncClient(None, scratch_dsn)
    try:
        return client._import_items(category, payload)
    finally:
        client._close_conn()


def _linked(cur, track) -> dict:
    cur.execute("""SELECT 'embeddings', s.imported FROM embeddings e
                     JOIN analysis_sources s ON s.id = e.analysis_source_id WHERE e.track_id = %(t)s
                   UNION ALL
                   SELECT 'features', s.imported FROM audio_features a
                     JOIN analysis_sources s ON s.id = a.analysis_source_id WHERE a.track_id = %(t)s""",
                {"t": track})
    return dict(cur.fetchall())


# -- The constraint ---------------------------------------------------------

def _uniques(cur) -> set:
    cur.execute("SELECT conname FROM pg_constraint WHERE conrelid = 'analysis_sources'::regclass "
                "AND contype = 'u'")
    return {r[0] for r in cur.fetchall()}


def test_a_fresh_database_takes_a_row_per_origin_and_declaration(conn):
    """001, then every delta: 018's tail adds the two-column constraint back
    after 001, and 055 drops it by name — beside it, every twin insert would
    fail."""
    with conn.cursor() as cur:
        assert _uniques(cur) == {"uq_asrc_track_declaration_copy"}
        track = _track(cur)
        first = _source(cur, track, FP)
        twin = _source(cur, track, FP, imported=True)
        edit = _source(cur, track, FP, duration=205)
        undeclared = _source(cur, track, FP, duration=None)
        hires = _source(cur, track, FP, bit_depth=24)
        stream = _source(cur, track, FP, provider="lossless-test")
        assert len({first, twin, edit, undeclared, hires, stream}) == 6
        with pytest.raises(psycopg2.errors.UniqueViolation):      # an imported row: one copy
            _source(cur, track, FP, imported=True, lossless=False)
        with pytest.raises(psycopg2.errors.UniqueViolation):
            _source(cur, track, FP, imported=True)
        with pytest.raises(psycopg2.errors.UniqueViolation):      # NULLS NOT DISTINCT
            _source(cur, track, FP, duration=None)


def test_the_delta_moves_an_earlier_node_to_the_per_origin_key_and_runs_again_as_a_no_op(conn):
    sql = MIGRATION.read_text()
    with conn.cursor() as cur:
        track = _track(cur)
        kept = _source(cur, track, FP, imported=True)
        cur.execute("ALTER TABLE analysis_sources DROP CONSTRAINT uq_asrc_track_declaration_copy")
        cur.execute("ALTER TABLE analysis_sources DROP COLUMN material_of")
        cur.execute("ALTER TABLE analysis_sources DROP COLUMN copy_rank")
        cur.execute("ALTER TABLE analysis_sources ADD CONSTRAINT uq_asrc_track_chromaprint "
                    "UNIQUE (track_id, chromaprint_key)")
        cur.execute(sql)
        cur.execute(sql)
        assert _uniques(cur) == {"uq_asrc_track_declaration_copy"}
        cur.execute("SELECT copy_rank FROM analysis_sources WHERE id = %s", (kept,))
        assert cur.fetchone() == (-1000,)
        cur.execute("SELECT indexdef FROM pg_indexes WHERE indexname = 'idx_analysis_sources_material'")
        assert "WHERE (material_of IS NOT NULL)" in cur.fetchone()[0]
        _source(cur, track, FP, material_of=kept)                    # its twin, in its group
        assert [(r[0] == kept, r[1], r[2]) for r in _rows(cur, track)] == [
            (True, True, None), (False, False, kept)]


def test_a_root_deleted_leaves_its_members_roots_of_their_own(conn):
    """SET NULL is the backstop: a split group costs at most another
    analysis."""
    with conn.cursor() as cur:
        track = _track(cur)
        root = _source(cur, track, FP)
        member = _source(cur, track, NEAR, material_of=root)
        cur.execute("DELETE FROM analysis_sources WHERE id = %s", (root,))
        assert [(r[0], r[2]) for r in _rows(cur, track)] == [(member, None)]


# -- Nothing flips a row ----------------------------------------------------

def test_a_file_registered_over_an_imported_address_makes_its_own_twin(conn, session, prints):
    with conn.cursor() as cur:
        track = _track(cur)
        foreign = _source(cur, track, FP, imported=True)
        _embedding(cur, track, foreign)
        mf = _file(cur, track, "/music/a.flac")
    prints["/music/a.flac"] = FP
    sid = _register(session, conn, track, mf)
    with conn.cursor() as cur:
        assert [(r[0], r[1], r[2], r[3]) for r in _rows(cur, track)] == [
            (foreign, True, None, None),           # still the author's, still unsigned here
            (sid, False, foreign, mf)]             # a twin joins with no comparison
        assert _linked(cur, track) == {"embeddings": True}


def test_a_stream_registered_over_an_imported_address_makes_its_own_twin(conn, session, prints):
    with conn.cursor() as cur:
        track = _track(cur)
        foreign = _source(cur, track, FP, imported=True)
    prints.update(stream=FP, stream_dur=240)
    sid = provenance.create_stream_source(session, track, SPOOLED, "lossless-test", True,
                                          ("embeddings", "audio_features"))
    session.commit()
    with conn.cursor() as cur:
        assert [(r[0], r[1], r[2], r[4]) for r in _rows(cur, track)] == [
            (foreign, True, None, None), (sid, False, foreign, "lossless-test")]


def test_the_importer_links_an_authors_records_to_its_own_twin_under_a_first_hand_row(
        conn, scratch_dsn):
    """This node registered the address (a pass that fingerprinted the file
    and has not analysed it yet): the author's segments and features link to
    an imported twin, never to the first-hand row."""
    with conn.cursor() as cur:
        track = _track(cur)
        segments, features = _payloads(conn, track, FP)
        own = _source(cur, track, FP)
    assert _import(scratch_dsn, "segments", segments) == 1
    assert _import(scratch_dsn, "audio_features", features) == 1
    with conn.cursor() as cur:
        [first, twin] = _rows(cur, track)
        assert (first[0], first[1], first[2]) == (own, False, None)
        assert (twin[1], twin[2]) == (True, own)
        assert _linked(cur, track) == {"embeddings": True, "features": True}
        cur.execute("SELECT DISTINCT analysis_source_id FROM embeddings WHERE track_id = %(t)s "
                    "UNION SELECT analysis_source_id FROM audio_features WHERE track_id = %(t)s",
                    {"t": track})
        assert cur.fetchall() == [(twin[0],)]


def test_an_imported_row_new_on_its_track_joins_a_similar_row_by_the_rule(conn, scratch_dsn):
    with conn.cursor() as cur:
        near, far = _track(cur), _track(cur)
        near_segments, _f = _payloads(conn, near, NEAR)
        far_segments, _f = _payloads(conn, far, NEAR, duration=250)
        mine = _source(cur, near, FP)
        _source(cur, far, FP)
    assert _import(scratch_dsn, "segments", near_segments) == 1
    assert _import(scratch_dsn, "segments", far_segments) == 1
    with conn.cursor() as cur:
        assert [r[2] for r in _rows(cur, near)] == [None, mine]
        assert [r[2] for r in _rows(cur, far)] == [None, None]     # ten seconds apart: an edit


def test_an_item_the_importer_drops_leaves_no_twin(conn, scratch_dsn):
    """Protected (this node's own analysis): dropped before provenance is
    registered — the master's seed import would otherwise put an imported
    twin nothing links to beside every seed track it analysed itself."""
    with conn.cursor() as cur:
        track = _track(cur)
        segments, features = _payloads(conn, track, FP)
        own = _source(cur, track, FP)
        _embedding(cur, track, own)
        cur.execute("INSERT INTO audio_features (track_id, bpm, analysis_source_id) "
                    "VALUES (%s, 99, %s)", (track, own))
    assert _import(scratch_dsn, "segments", segments) == 0
    assert _import(scratch_dsn, "audio_features", features) == 0
    with conn.cursor() as cur:
        assert [(r[0], r[1]) for r in _rows(cur, track)] == [(own, False)]


def test_sign_never_signs_an_imported_twins_record_whose_seal_a_shed_removed(
        conn, scratch_dsn, session, monkeypatch):
    """The hole the per-origin key closes: before it, the import linked the
    author's segments to the first-hand row of their address, and after a
    rename's or a merge's shed this node signed them as its own."""
    monkeypatch.setattr(p2p_identity, "_signing_key_cache", NODE)
    with conn.cursor() as cur:
        track, mine = _track(cur), _track(cur)
        segments, features = _payloads(conn, track, FP)
        _source(cur, track, FP)
        _embedding(cur, mine, _source(cur, mine, OTHER))         # this node's own, unsigned
    assert _import(scratch_dsn, "segments", segments) == 1
    assert _import(scratch_dsn, "audio_features", features) == 1
    identity._shed_track_seals(session, track)
    session.commit()

    stage = psycopg2.connect(scratch_dsn, cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        assert sign_audio.sign(stage).signed == 1                # its own segment, nothing else
    finally:
        stage.close()
    with conn.cursor() as cur:
        cur.execute("""SELECT e.track_id::text, es.author_pubkey FROM embedding_segments es
                         JOIN embeddings e ON e.id = es.embedding_id ORDER BY 1, es.segment_index""")
        signed = cur.fetchall()
        assert {a for t, a in signed if t == track} == {None}
        assert [a for t, a in signed if t == mine] == [pub(NODE)]
        cur.execute("SELECT author_pubkey FROM audio_features WHERE track_id = %s", (track,))
        assert cur.fetchone() == (None,)


# -- "Held" is first-hand or sealed ------------------------------------------

def _gaps(conn) -> set:
    """The walk's gap set: the tracks of the artists with a gap."""
    return {r["track"] for r in sync_queries.db_query(conn, sync_queries.gap_tracks_sql(True))}


class _Peer:
    """A peer that holds the author's sealed analysis of the tracks."""
    base_url = "https://peer:1"
    peer_pubkey = "ab" * 32

    def __init__(self, payloads):
        self.payloads, self.pulls = payloads, []

    def get_health(self):
        return {"capabilities": ["segments"]}

    def sync_inventory(self, track_uuids):
        held = [t for t in track_uuids if t in self.payloads]
        return {"tracks": held, "embeddings": [[t, 2, 3] for t in held],
                "audio_features": [[t, 2] for t in held]}

    def sync_pull(self, category, uuids, headers=None):
        self.pulls.append((category, sorted(uuids)))
        key = "segments" if category == "segments" else "audio_features"
        items = [it for t in uuids for it in self.payloads[t][key]["items"]]
        batches = {}
        for t in uuids:
            batches.update(self.payloads[t][key]["batches"])
        return {"category": key, "items": items, "batches": batches}


def test_an_imported_record_a_shed_unsealed_is_a_gap_its_authors_sealed_version_fills(
        conn, scratch_dsn, session):
    with conn.cursor() as cur:
        shed, sealed = _track(cur, "shed"), _track(cur, "sealed")
        artist = str(uuid.uuid4())
        cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'Held')", (artist,))
        cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')",
                    (shed, artist))
        payloads = {t: dict(zip(("segments", "audio_features"), _payloads(conn, t, FP)))
                    for t in (shed, sealed)}
        for t in (shed, sealed):                          # its instruments its own: no gap there
            cur.execute("INSERT INTO track_instruments (track_id, instruments, analysis_source_id, "
                        "analysis_version) VALUES (%s, '{}', %s, 2)", (t, _source(cur, t, OTHER)))
    for t in (shed, sealed):
        assert _import(scratch_dsn, "segments", payloads[t]["segments"]) == 1
        assert _import(scratch_dsn, "audio_features", payloads[t]["audio_features"]) == 1
    assert _gaps(conn) == set()
    identity._shed_track_seals(session, shed)
    session.commit()

    # the gap sets and the carry see the gap ...
    assert _gaps(conn) == {shed}
    with conn.cursor() as cur:
        cur.execute(f"""SELECT u::text FROM unnest(%s::uuid[]) u
                         WHERE {sync_queries._LACKS['segments'].format(t='u')}
                           AND {sync_queries._LACKS['audio_features'].format(t='u')}""",
                    ([shed, sealed],))
        assert cur.fetchall() == [(shed,)]
    # ... the planner asks for it and nothing held ...
    peer = _Peer(payloads)
    stats = sync_client.SyncClient(peer, scratch_dsn).run_sync(sync_client.Gaps([shed, sealed]))
    assert peer.pulls == [("segments", [shed]), ("audio-features", [shed])]
    assert stats == {"segments": 1, "audio_features": 1, "instruments": 0}
    # ... and the import replaces it with the author's sealed records
    with conn.cursor() as cur:
        cur.execute("""SELECT count(*) FILTER (WHERE es.signature IS NULL), count(*)
                         FROM embedding_segments es JOIN embeddings e ON e.id = es.embedding_id
                        WHERE e.track_id = %s""", (shed,))
        assert cur.fetchone() == (0, 3)
        cur.execute("SELECT author_pubkey FROM audio_features WHERE track_id = %s", (shed,))
        assert cur.fetchone() == (pub(AUTHOR),)
    assert _gaps(conn) == set()


def test_first_hand_analysis_stays_held_sealed_or_not(conn, scratch_dsn):
    with conn.cursor() as cur:
        track = _track(cur)
        payloads = {track: dict(zip(("segments", "audio_features"), _payloads(conn, track, FP)))}
        own = _source(cur, track, OTHER)
        _embedding(cur, track, own)                              # unsigned, its own
        cur.execute("INSERT INTO audio_features (track_id, bpm, analysis_source_id, "
                    "analysis_version) VALUES (%s, 99, %s, 2)", (track, own))
    peer = _Peer(payloads)
    sync_client.SyncClient(peer, scratch_dsn).run_sync(sync_client.Gaps([track]))
    assert peer.pulls == []


# -- The merge, by key and origin, and into the target's groups -------------

def _merge(session, old, new):
    identity._update_track_uuid(session, old, new)
    session.commit()


def test_a_merge_keeps_an_authors_row_its_own_twin_of_the_targets_first_hand_row(
        conn, session, scratch_dsn):
    """Before: the moving records re-pointed at whatever target row had their
    address — this node's own — and were this node's to sign after the
    merge's shed."""
    with conn.cursor() as cur:
        old, new = _track(cur, "old"), _track(cur, "new")
        segments, features = _payloads(conn, old, FP)
        own = _source(cur, new, FP)                       # registered here, not analysed yet
    assert _import(scratch_dsn, "segments", segments) == 1
    _merge(session, old, new)
    with conn.cursor() as cur:
        [first, twin] = _rows(cur, new)
        assert (first[0], first[1], first[2]) == (own, False, None)
        assert (twin[1], twin[2]) == (True, own)
        assert _linked(cur, new) == {"embeddings": True}


def test_a_merge_drops_a_duplicate_of_one_origin_and_re_points_its_members_first(conn, session):
    with conn.cursor() as cur:
        old, new = _track(cur, "old"), _track(cur, "new")
        target = _source(cur, new, OTHER, imported=True)
        target_member = _source(cur, new, FP, imported=True, material_of=target)
        dup = _source(cur, old, FP, imported=True)
        member = _source(cur, old, NEAR, imported=True, material_of=dup)
        _embedding(cur, old, dup)
        cur.execute("INSERT INTO audio_features (track_id, bpm, analysis_source_id) "
                    "VALUES (%s, 99, %s)", (old, member))
    _merge(session, old, new)
    with conn.cursor() as cur:
        rows = {r[0]: r for r in _rows(cur, new)}
        assert set(rows) == {target, target_member, member}     # the duplicate is gone
        assert rows[member][2] == target                         # its root's root, never a member
        cur.execute("SELECT analysis_source_id FROM embeddings WHERE track_id = %s", (new,))
        assert cur.fetchone() == (target_member,)
        cur.execute("SELECT analysis_source_id FROM audio_features WHERE track_id = %s", (new,))
        assert cur.fetchone() == (member,)


def test_a_moving_root_joins_the_targets_group_with_its_members(conn, session):
    """Two levels: the moving root joins the target's root by the rule, and
    its members re-point there."""
    with conn.cursor() as cur:
        old, new = _track(cur, "old"), _track(cur, "new")
        target = _source(cur, new, FP)
        root = _source(cur, old, NEAR)
        member = _source(cur, old, NEARER, material_of=root)
        far = _source(cur, old, OTHER)
        _embedding(cur, old, member)
        cur.execute("INSERT INTO audio_features (track_id, bpm, analysis_source_id) "
                    "VALUES (%s, 99, %s)", (old, root))
        cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, 'other', 512)",
                    (str(uuid.UUID(int=0xB3)),))
        cur.execute("""INSERT INTO embeddings (track_id, model_id, vector, analysis_source_id)
                       VALUES (%s, %s, %s::vector, %s)""",
                    (old, str(uuid.UUID(int=0xB3)), "[" + ",".join(["0.02"] * 512) + "]", far))
    _merge(session, old, new)
    with conn.cursor() as cur:
        rows = {r[0]: r[2] for r in _rows(cur, new)}
        assert rows == {target: None, root: target, member: target, far: None}


def test_a_merge_moves_each_kind_the_target_lacks_and_sheds_only_the_moved_seals(
        conn, session, scratch_dsn):
    """The target wins on embeddings (its own, sealed — they keep their
    seals) and has no features: the old track's features move."""
    with conn.cursor() as cur:
        old, new = _track(cur, "old"), _track(cur, "new")
        seal_track(cur, NODE, new, MODEL, recording=str(uuid.uuid4()), first_hand=True,
                   chromaprint=OTHER)
        cur.execute("DELETE FROM audio_features WHERE track_id = %s", (new,))
        _segments, features = _payloads(conn, old, FP)
    assert _import(scratch_dsn, "audio_features", features) == 1
    _merge(session, old, new)
    with conn.cursor() as cur:
        cur.execute("""SELECT count(*) FROM embedding_segments es JOIN embeddings e
                         ON e.id = es.embedding_id
                        WHERE e.track_id = %s AND es.signature IS NOT NULL""", (new,))
        assert cur.fetchone()[0] == 3
        cur.execute("""SELECT a.bpm, a.signature, s.imported FROM audio_features a
                         JOIN analysis_sources s ON s.id = a.analysis_source_id
                        WHERE a.track_id = %s""", (new,))
        assert cur.fetchone() == (120.5, None, True)


# -- The passes: the skip by rank, the predicates' group arm -----------------

# The sonic pass's queue, by the record each row lacks
EMBEDDINGS = embeddings.PENDING_SQL + " AND q.embedding_pending"
FEATURES = embeddings.PENDING_SQL + " AND q.features_pending"


def _pending(session, track, sql, reanalyze=False) -> bool:
    from sqlalchemy import text
    return bool(session.execute(text(f"SELECT 1 FROM ({sql}) q WHERE q.track_id = :t"),
                                {"min_seconds": 10, "reanalyze": reanalyze, "t": track}).fetchall())


def _elect(cur, track, mf):
    cur.execute("UPDATE media_files SET is_analysis_source = false WHERE track_id = %s", (track,))
    cur.execute("UPDATE media_files SET is_analysis_source = true WHERE id = %s", (mf,))


@pytest.mark.parametrize("old_bits,new_bits,skips", [(16, 16, True), (24, 16, False),
                                                     (16, 24, True)])
def test_a_file_of_the_analysed_material_skips_by_rank_and_stays_done(
        conn, session, prints, old_bits, new_bits, skips):
    """Another rip of the analysed master, or the same file under another
    decoder: the pass registers it, the rule joins its row to the analysis's
    group, and a rank no higher has nothing to compute — nor is it asked
    again. A better rip (CD over 24-bit) is analysed; with the print equal
    too, see test_a_better_copy_of_one_declaration_re_derives_its_records."""
    with conn.cursor() as cur:
        track = _track(cur)
        a = _file(cur, track, "/music/a.flac", bit_depth=old_bits)
        b = _file(cur, track, "/music/b.flac", bit_depth=new_bits, source=False)
    prints.update({"/music/a.flac": FP, "/music/b.flac": NEAR})
    first = _register(session, conn, track, a)
    with conn.cursor() as cur:
        _embedding(cur, track, first)
        cur.execute("INSERT INTO audio_features (track_id, bpm, analysis_source_id) "
                    "VALUES (%s, 99, %s)", (track, first))
        _elect(cur, track, b)
    for sql in (EMBEDDINGS, FEATURES):
        assert _pending(session, track, sql)                    # unregistered: asked once
    second = _register(session, conn, track, b)
    with conn.cursor() as cur:
        assert [r[2] for r in _rows(cur, track)] == [None, first]
    assert provenance.held_in_group(session, second, "embeddings", model_id=MODEL) is skips
    assert provenance.held_in_group(session, second, "audio_features") is skips
    for sql in (EMBEDDINGS, FEATURES):
        assert _pending(session, track, sql) is not skips


def test_another_material_on_the_track_is_analysed(conn, session, prints):
    with conn.cursor() as cur:
        track = _track(cur)
        a = _file(cur, track, "/music/a.flac")
        b = _file(cur, track, "/music/b.flac", source=False)
    prints.update({"/music/a.flac": FP, "/music/b.flac": OTHER})
    first = _register(session, conn, track, a)
    with conn.cursor() as cur:
        _embedding(cur, track, first)
        _elect(cur, track, b)
    second = _register(session, conn, track, b)
    assert not provenance.held_in_group(session, second, "embeddings", model_id=MODEL)
    assert _pending(session, track, EMBEDDINGS)


def test_imported_analysis_never_skips_a_first_hand_pass_and_stays_the_policys(
        conn, session, prints):
    """An owned track's imported analysis: re-derived only under
    enrichment.reanalyze_imported, and then never skipped in its favour."""
    with conn.cursor() as cur:
        track = _track(cur)
        foreign = _source(cur, track, NEAR, imported=True)
        _embedding(cur, track, foreign)
        mf = _file(cur, track, "/music/a.flac")
    prints["/music/a.flac"] = FP
    assert not _pending(session, track, EMBEDDINGS)
    assert _pending(session, track, EMBEDDINGS, reanalyze=True)
    sid = _register(session, conn, track, mf)
    with conn.cursor() as cur:
        assert [r[2] for r in _rows(cur, track)] == [None, foreign]
    assert not provenance.held_in_group(session, sid, "embeddings", model_id=MODEL)
    assert _pending(session, track, EMBEDDINGS, reanalyze=True)


# -- A stream already held ---------------------------------------------------

def test_a_stream_of_material_held_higher_in_its_group_is_already_held(conn, session, prints):
    with conn.cursor() as cur:
        track = _track(cur)
        mf = _file(cur, track, "/music/a.flac")
    prints.update({"/music/a.flac": FP, "stream": NEAR, "stream_dur": 241})
    own = _register(session, conn, track, mf)
    with conn.cursor() as cur:
        _embedding(cur, track, own)
        _features(cur, track, own)
    assert provenance.create_stream_source(session, track, SPOOLED, "lossless-test", True,
                                           ("embeddings", "audio_features")) is None
    session.rollback()
    with conn.cursor() as cur:
        assert len(_rows(cur, track)) == 1


@pytest.mark.parametrize("held", [(), ("embeddings",), ("audio_features",)])
def test_a_stream_is_already_held_only_for_the_kinds_a_better_copy_holds(
        conn, session, prints, held):
    """Held per kind (the tagger-alone path): the owned file's row holding
    the sonic records, or some of them, leaves the stream the kinds it does
    not hold — the instruments of a track whose file was never tagged here
    among them — and an embedding without its segments holds nothing."""
    with conn.cursor() as cur:
        track = _track(cur)
        mf = _file(cur, track, "/music/a.flac")
    prints.update({"/music/a.flac": FP, "stream": NEAR, "stream_dur": 241})
    own = _register(session, conn, track, mf)
    with conn.cursor() as cur:
        if "embeddings" in held:
            _embedding(cur, track, own)
        else:       # a legacy mean, its segments never made
            cur.execute("""INSERT INTO embeddings (track_id, model_id, vector, analysis_source_id,
                                                   analysis_version)
                           VALUES (%s, %s, %s::vector, %s, 2)""",
                        (track, MODEL, "[" + ",".join(["0.03"] * 512) + "]", own))
        if "audio_features" in held:
            _features(cur, track, own)
    for kinds in (("embeddings", "audio_features"), ("track_instruments",),
                  ("embeddings", "audio_features", "track_instruments")):
        sid = provenance.create_stream_source(session, track, SPOOLED, "lossless-test", True,
                                              kinds)
        assert (sid is None) is all(k in held for k in kinds)
        if sid is not None:
            for k in kinds:
                assert provenance.held_in_group(session, sid, k) is (k in held)
        session.rollback()


def test_a_lossy_stream_under_a_lossless_one_is_held_and_a_better_stream_is_not(
        conn, session, prints):
    with conn.cursor() as cur:
        lossless, lossy = _track(cur), _track(cur)
        _features(cur, lossless, _source(cur, lossless, FP, provider="lossless-test"))
        _features(cur, lossy, _source(cur, lossy, FP, provider="lossy-test", lossless=False))
    prints.update(stream=NEAR, stream_dur=240)
    assert provenance.create_stream_source(session, lossless, SPOOLED, "lossy-test", False,
                                           ("audio_features",)) is None
    better = provenance.create_stream_source(session, lossy, SPOOLED, "lossless-test", True,
                                             ("audio_features",))
    session.commit()
    with conn.cursor() as cur:
        assert [r[2] for r in _rows(cur, lossy)][-1] is not None and better is not None


def test_an_imported_twin_holds_nothing_against_a_stream(conn, session, prints):
    with conn.cursor() as cur:
        track = _track(cur)
        _source(cur, track, NEAR, imported=True)
    prints.update(stream=FP, stream_dur=240)
    assert provenance.create_stream_source(session, track, SPOOLED, "lossy-test", False,
                                           ("embeddings", "audio_features")) is not None


# -- A declaration never changes under its records -----------------------------

def _features(cur, track, source):
    cur.execute("INSERT INTO audio_features (track_id, bpm, analysis_source_id, analysis_version) "
                "VALUES (%s, 99, %s, 2)", (track, source))


def _grid(cur, track, source, duration) -> tuple:
    vec = "[" + ",".join(["0.03"] * 512) + "]"
    cur.execute("""INSERT INTO embeddings (track_id, model_id, vector, analysis_source_id,
                                           analysis_version)
                   VALUES (%s, %s, %s::vector, %s, 2) RETURNING id""", (track, MODEL, vec, source))
    eid = cur.fetchone()[0]
    idxs = embeddings.segment_grid_indices(duration)
    for i in idxs:
        cur.execute("INSERT INTO embedding_segments (embedding_id, segment_index, vector) "
                    "VALUES (%s, %s, %s::vector)", (eid, i, vec))
    return eid, idxs


def _sign(scratch_dsn) -> int:
    stage = psycopg2.connect(scratch_dsn, cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        return sign_audio.sign(stage).signed
    finally:
        stage.close()


def _seal_own(cur, eid, track, fp, duration):
    """This node's seal on each segment of `eid`, as sign_audio makes it."""
    cur.execute("SELECT id, segment_index, vector::text FROM embedding_segments "
                "WHERE embedding_id = %s", (eid,))
    for sid, i, vec in cur.fetchall():
        sig = rs.sign(rs.segment_payload(pub(NODE), track, fp, duration, MODEL, i,
                                         rs.vector_hash(sign_audio._vector_bytes(vec)),
                                         grid_version=rs.GRID_VERSION), NODE)
        cur.execute("UPDATE embedding_segments SET author_pubkey = %s, signature = %s "
                    "WHERE id = %s", (pub(NODE), sig, sid))


def _verifies(cur, eid, track, fp) -> bool:
    """Every segment's seal verifies against its row's declaration, and the
    grid fits the duration a receiver reads off it."""
    cur.execute("""SELECT es.segment_index, es.vector::text, es.signature, es.author_pubkey,
                          s.duration_seconds, s.grid_version
                     FROM embedding_segments es JOIN embeddings e ON e.id = es.embedding_id
                     JOIN analysis_sources s ON s.id = e.analysis_source_id
                    WHERE e.id = %s ORDER BY es.segment_index""", (eid,))
    segs = cur.fetchall()
    return bool(segs) and all(
        sig and rs.verify(rs.segment_payload(author, track, fp, duration, MODEL, i,
                                             rs.vector_hash(sign_audio._vector_bytes(vec)),
                                             grid_version=grid), sig, author)
        for i, vec, sig, author, duration, grid in segs) and sync_client._on_the_grid(
        [{"i": r[0]} for r in segs], segs[0][4])


def test_an_edit_with_the_albums_opening_is_another_material_and_analysed(
        conn, session, prints, scratch_dsn, monkeypatch):
    """The album version (245 s) analysed and sealed; the single edit (205 s)
    elected — the same opening, the same print. It is a row of its own,
    another material (the duration is the second key): the pass computes it,
    and the album's grid keeps its row and its seals. Before, the album's
    row took the edit's duration, the pass skipped, and the album's 24
    windows were sealed as 205 s — off the grid at every receiver."""
    monkeypatch.setattr(p2p_identity, "_signing_key_cache", NODE)
    with conn.cursor() as cur:
        track = _track(cur)
        album = _file(cur, track, "/music/album.flac", duration=245)
        single = _file(cur, track, "/music/single.flac", duration=205, source=False)
    prints.update({"/music/album.flac": FP, "/music/single.flac": FP})
    first = _register(session, conn, track, album)
    with conn.cursor() as cur:
        eid, idxs = _grid(cur, track, first, 245)
    assert _sign(scratch_dsn) == len(idxs)
    with conn.cursor() as cur:
        _elect(cur, track, single)
    second = _register(session, conn, track, single)
    assert second != first
    with conn.cursor() as cur:
        assert [(r[0], r[2]) for r in _rows(cur, track)] == [(first, None), (second, None)]
        cur.execute("SELECT duration_seconds FROM analysis_sources WHERE id = %s", (first,))
        assert cur.fetchone() == (245,)
        assert _verifies(cur, eid, track, FP)
    assert not provenance.held_in_group(session, second, "embeddings", model_id=MODEL)
    assert _pending(session, track, EMBEDDINGS)
    assert _sign(scratch_dsn) == 0                                   # nothing to seal again


def test_another_duration_within_the_bound_joins_and_keeps_its_records_sealed(
        conn, session, prints):
    """A stream declared 241 s, the owned file 240 s: one material, another
    declaration — a row of its own in the stream's group. The stream's
    records stay under the row they were sealed with (they verify), and the
    file, a better copy, is analysed."""
    with conn.cursor() as cur:
        track = _track(cur)
        stream = _source(cur, track, FP, provider="lossless-test", duration=241)
        eid = _embedding(cur, track, stream)
        _seal_own(cur, eid, track, FP, 241)
        mf = _file(cur, track, "/music/a.flac", duration=240)
    prints["/music/a.flac"] = FP
    sid = _register(session, conn, track, mf)
    with conn.cursor() as cur:
        assert [(r[0], r[2], r[3]) for r in _rows(cur, track)] == [
            (stream, None, None), (sid, stream, mf)]
        cur.execute("SELECT duration_seconds FROM analysis_sources WHERE id = %s", (stream,))
        assert cur.fetchone() == (241,)
        assert _verifies(cur, eid, track, FP)
    assert not provenance.held_in_group(session, sid, "embeddings", model_id=MODEL)


def test_a_duration_declared_where_none_was_is_another_row_and_the_old_seal_still_verifies(
        conn, session, prints):
    with conn.cursor() as cur:
        track = _track(cur)
        stream = _source(cur, track, FP, provider="lossless-test", duration=None)
        eid = _embedding(cur, track, stream)
        cur.execute("SELECT vector::text FROM embedding_segments WHERE embedding_id = %s", (eid,))
        vh = rs.vector_hash(sign_audio._vector_bytes(cur.fetchone()[0]))
        sig = rs.sign(rs.segment_payload(pub(NODE), track, FP, None, MODEL, 0, vh,
                                         grid_version=1), NODE)
        cur.execute("UPDATE embedding_segments SET author_pubkey = %s, signature = %s "
                    "WHERE embedding_id = %s", (pub(NODE), sig, eid))
        mf = _file(cur, track, "/music/a.flac", duration=240)
    prints["/music/a.flac"] = FP
    sid = _register(session, conn, track, mf)
    assert sid != stream
    with conn.cursor() as cur:
        cur.execute("SELECT duration_seconds FROM analysis_sources WHERE id = %s", (stream,))
        assert cur.fetchone() == (None,)
        cur.execute("SELECT signature FROM embedding_segments WHERE embedding_id = %s", (eid,))
        assert cur.fetchone() == (sig,)
    assert rs.verify(rs.segment_payload(pub(NODE), track, FP, None, MODEL, 0, vh, grid_version=1),
                     sig, pub(NODE))


@pytest.mark.parametrize("before,after", [
    # a lossy stream, then the owned lossless file of the equal print
    (dict(provider="lossy-test", lossless=False, bit_depth=None), dict(bit_depth=16)),
    # a 24-bit file, then the CD rip of the equal print (hi-res→CD prints alike, as measured)
    (dict(bit_depth=24), dict(bit_depth=16)),
])
def test_a_better_copy_of_one_declaration_is_a_row_of_its_own_and_its_passes_replace(
        conn, session, prints, before, after):
    """No registration deletes a record or rewrites a row's copy: the better
    copy is a row of its own in the group, the lesser copy's records stay
    linked to the row they were made from — never a gap the sync could fill
    — and both passes are pending until they replace them at their saves."""
    with conn.cursor() as cur:
        track = _track(cur)
        if "provider" in before:
            first = _source(cur, track, FP, provider=before["provider"],
                            lossless=before["lossless"], bit_depth=before["bit_depth"])
        else:
            old = _file(cur, track, "/music/old.flac", bit_depth=before["bit_depth"], source=False)
            first = _source(cur, track, FP, media_file=old, bit_depth=before["bit_depth"])
        _embedding(cur, track, first)
        _features(cur, track, first)
        cur.execute("SELECT provider_id, media_file_id, is_lossless, bit_depth "
                    "FROM analysis_sources WHERE id = %s", (first,))
        claims = cur.fetchone()
        mf = _file(cur, track, "/music/a.flac", bit_depth=after["bit_depth"])
    prints["/music/a.flac"] = FP
    second = _register(session, conn, track, mf)
    with conn.cursor() as cur:
        assert second != first
        assert [(r[0], r[2]) for r in _rows(cur, track)] == [(first, None), (second, first)]
        cur.execute("SELECT provider_id, media_file_id, is_lossless, bit_depth "
                    "FROM analysis_sources WHERE id = %s", (first,))
        assert cur.fetchone() == claims
        assert _linked(cur, track) == {"embeddings": False, "features": False}
    assert not provenance.held_in_group(session, second, "embeddings", model_id=MODEL)
    assert _pending(session, track, EMBEDDINGS)
    assert _pending(session, track, FEATURES)
    assert not provenance.outranked(session, first, second)     # the passes' saves replace
    assert provenance.outranked(session, second, first)


def test_a_lesser_copy_of_one_declaration_is_a_row_of_its_own_and_skips(conn, session, prints):
    """The CD rip analysed, a 24-bit copy of the equal print elected: a row
    of its own in the CD's group, the CD's records stay where they are, the
    pass has nothing to compute, nothing is asked again."""
    with conn.cursor() as cur:
        track = _track(cur)
        cd = _file(cur, track, "/music/cd.flac", bit_depth=16, source=False)
        first = _source(cur, track, FP, media_file=cd)
        _embedding(cur, track, first)
        _features(cur, track, first)
        hires = _file(cur, track, "/music/a.flac", bit_depth=24)
    prints["/music/a.flac"] = FP
    second = _register(session, conn, track, hires)
    with conn.cursor() as cur:
        assert [(r[0], r[2], r[3]) for r in _rows(cur, track)] == [
            (first, None, cd), (second, first, hires)]
        assert _linked(cur, track) == {"embeddings": False, "features": False}
    assert provenance.held_in_group(session, second, "embeddings", model_id=MODEL)
    assert not _pending(session, track, EMBEDDINGS)
    assert not _pending(session, track, FEATURES)


def test_an_equal_copy_registered_again_takes_only_the_rows_file(conn, session, prints):
    with conn.cursor() as cur:
        track = _track(cur)
        a = _file(cur, track, "/music/a.flac", source=False)
        first = _source(cur, track, FP, media_file=a)
        _embedding(cur, track, first)
        b = _file(cur, track, "/music/b.flac")
    prints["/music/b.flac"] = FP
    assert _register(session, conn, track, b) == first
    with conn.cursor() as cur:
        assert [(r[0], r[3]) for r in _rows(cur, track)] == [(first, b)]
        assert _linked(cur, track) == {"embeddings": False}


def test_a_second_authors_record_of_one_print_and_another_duration_has_a_row_of_its_own(
        conn, scratch_dsn):
    """Author X's segments at 240 s, author Y's features of the same print at
    241 s: Y's record lives under its own declaration and is served with it,
    so it verifies at the next node too."""
    second = Ed25519PrivateKey.generate()
    with conn.cursor() as cur:
        track = _track(cur)
        segments, _f = _payloads(conn, track, FP, duration=240)
        seal_track(cur, second, track, MODEL, recording=str(uuid.uuid4()), chromaprint=FP,
                   duration=241)
        features = sync_queries.pull_audio_features(conn, [track])
        for table in ("track_mbids", "embeddings", "audio_features"):
            cur.execute(f"DELETE FROM {table} WHERE track_id = %s", (track,))
        cur.execute("DELETE FROM analysis_sources WHERE track_id = %s", (track,))
    assert _import(scratch_dsn, "segments", segments) == 1
    assert _import(scratch_dsn, "audio_features", features) == 1
    with conn.cursor() as cur:
        cur.execute("SELECT duration_seconds, material_of IS NOT NULL FROM analysis_sources "
                    "WHERE track_id = %s ORDER BY id", (track,))
        assert cur.fetchall() == [(240, False), (241, True)]       # one material, two rows
    served = sync_queries.pull_audio_features(conn, [track])["items"][0]
    assert (served["author_pubkey"], served["provenance"]["duration_seconds"]) == (pub(second), 241)
    assert rs.verify(rs.features_payload(served["author_pubkey"], track, FP, 241,
                                         served["analysis_version"],
                                         rs.blake2b_hex(rs.canonical_features_blob(served))),
                     served["signature"], served["author_pubkey"])


def test_a_merge_moves_a_grid_as_a_row_of_its_own_declaration(conn, session, scratch_dsn,
                                                             monkeypatch):
    """The album's grid (245 s) merging onto a track that registered the edit
    (205 s) of the equal print: no duplicate — its own row, another material,
    sealed again under its own declaration."""
    monkeypatch.setattr(p2p_identity, "_signing_key_cache", NODE)
    with conn.cursor() as cur:
        old, new = _track(cur, "old"), _track(cur, "new")
        own_old = _source(cur, old, FP, duration=245)
        eid, idxs = _grid(cur, old, own_old, 245)
        own_new = _source(cur, new, FP, duration=205)
    assert _sign(scratch_dsn) == len(idxs)
    _merge(session, old, new)
    assert _sign(scratch_dsn) == len(idxs)                           # shed by the uuid, sealed again
    with conn.cursor() as cur:
        cur.execute("SELECT analysis_source_id FROM embeddings WHERE id = %s", (eid,))
        assert cur.fetchone() == (own_old,)
        assert [(r[0], r[2]) for r in _rows(cur, new)] == [(own_old, None), (own_new, None)]
        assert _verifies(cur, eid, new, FP)


# -- The relink of a returned file, by the rule -------------------------------

def test_a_returned_file_finds_its_analysis_by_the_rule(conn, prints, monkeypatch):
    """A library moved to a node whose fpcalc prints it a bit otherwise: the
    unlinked row is linked to the file whose print is the same material; a
    file of another material, or of another cut, stays pending."""
    monkeypatch.setattr(provenance, "fingerprinter",
                        lambda: provenance.Fingerprinter("ok", "/usr/bin/fpcalc"))
    monkeypatch.setattr(provenance, "_unmatched", {})
    with conn.cursor() as cur:
        moved, other, edit = _track(cur, "moved"), _track(cur, "other"), _track(cur, "edit")
        for t in (moved, other, edit):
            _source(cur, t, FP)
        files = {moved: _file(cur, moved, "/music/moved.flac"),
                 other: _file(cur, other, "/music/other.flac"),
                 edit: _file(cur, edit, "/music/edit.flac", duration=270)}
    prints.update({"/music/moved.flac": NEAR, "/music/other.flac": OTHER, "/music/edit.flac": NEAR})
    assert provenance.relink_returned_files([moved, other, edit]) == 1
    with conn.cursor() as cur:
        linked = {t: _rows(cur, t)[0][3] for t in (moved, other, edit)}
    assert linked == {moved: files[moved], other: None, edit: None}


def _relinking(monkeypatch):
    monkeypatch.setattr(provenance, "fingerprinter",
                        lambda: provenance.Fingerprinter("ok", "/usr/bin/fpcalc"))
    monkeypatch.setattr(provenance, "_unmatched", {})


@pytest.mark.parametrize("away", [False, True])
def test_a_better_file_of_the_material_is_not_relinked_to_a_lesser_copys_analysis(
        conn, session, prints, monkeypatch, away):
    """An MP3 analysed, then the FLAC: the MP3 removed, or its copy away
    beside the FLAC. The FLAC prints within the rule of the MP3, but the
    analysis is the lesser copy's — the FLAC stays pending, and its pass
    registers it in the MP3 row's group and derives the better version."""
    _relinking(monkeypatch)
    with conn.cursor() as cur:
        track = _track(cur)
        mp3 = _file(cur, track, "/music/mp3/a.mp3", bit_depth=None, lossless=False)
    prints["/music/a.mp3"] = FP
    first = _register(session, conn, track, mp3)
    with conn.cursor() as cur:
        _embedding(cur, track, first)
        _features(cur, track, first)
        if away:
            cur.execute("UPDATE album_variants SET absent_since = now() WHERE id = "
                        "(SELECT album_variant_id FROM media_files WHERE id = %s)", (mp3,))
            flac = _file(cur, track, "/music/flac/a.flac", source=False)
            _elect(cur, track, flac)
        else:
            cur.execute("DELETE FROM media_files WHERE id = %s", (mp3,))
            flac = _file(cur, track, "/music/flac/a.flac")
    prints["/music/a.flac"] = NEAR
    assert provenance.relink_returned_files([track]) == 0
    assert _pending(session, track, EMBEDDINGS)
    assert _pending(session, track, FEATURES)
    second = _register(session, conn, track, flac)
    with conn.cursor() as cur:
        assert [r[2] for r in _rows(cur, track)] == [None, first]
    assert not provenance.held_in_group(session, second, "embeddings", model_id=MODEL)


def test_a_returned_file_of_the_rows_own_copy_is_relinked(conn, prints, monkeypatch):
    _relinking(monkeypatch)
    with conn.cursor() as cur:
        track = _track(cur)
        row = _source(cur, track, FP, bit_depth=16)
        mf = _file(cur, track, "/music/a.flac", bit_depth=16)
    prints["/music/a.flac"] = NEAR                 # another decoder's print of the same copy
    assert provenance.relink_returned_files([track]) == 1
    with conn.cursor() as cur:
        assert _rows(cur, track)[0][:4] == (row, False, None, mf)


def test_a_lesser_file_is_never_relinked_to_a_better_copys_row(conn, session, prints,
                                                              monkeypatch):
    """Probe P2 (round 3): the CD rip analysed, its features not yet made,
    the CD file removed, an MP3 of the material elected. Relinked, the MP3
    took the CD's row, its features were saved under the CD's claims, and
    the CD's return took that row as an equal copy — the MP3's features
    stood for the CD for good. Now the MP3 registers a row of its own; the
    CD's row keeps its claims for the CD's return."""
    _relinking(monkeypatch)
    with conn.cursor() as cur:
        track = _track(cur)
        cd = _file(cur, track, "/music/cd.flac", bit_depth=16)
    prints.update({"/music/cd.flac": FP, "/music/a.mp3": NEAR, "/music/cd2.flac": FP})
    row = _register(session, conn, track, cd)
    with conn.cursor() as cur:
        _embedding(cur, track, row)
        cur.execute("DELETE FROM media_files WHERE id = %s", (cd,))
        mp3 = _file(cur, track, "/music/a.mp3", bit_depth=None, lossless=False)
    assert provenance.relink_returned_files([track]) == 0
    src = provenance.get_or_create_local(session, track, mp3, "/music/a.mp3", 44100, None,
                                         False, 240)
    session.commit()
    assert src != row
    with conn.cursor() as cur:
        _features(cur, track, src)                     # the features pass's save of the MP3
        cur.execute("UPDATE media_files SET is_analysis_source = false WHERE id = %s", (mp3,))
        cd2 = _file(cur, track, "/music/cd2.flac", bit_depth=16)
    assert _register(session, conn, track, cd2) == row     # the CD back: its own row
    assert _pending(session, track, FEATURES)   # the CD's features
    assert not provenance.outranked(session, src, row)


def test_the_elected_file_replaces_another_materials_analysis_whatever_its_quality(
        conn, session, prints):
    """Before, a CD rip's analysis of another material refused the elected
    MP3's on every run, at a GPU pass each time; between copies of one
    material the quality still decides."""
    import types

    import numpy as np
    generator = embeddings.AudioEmbeddingGenerator.__new__(embeddings.AudioEmbeddingGenerator)
    model = types.SimpleNamespace(id=MODEL, name=rs.SEGMENT_MODEL_NAME)
    vec = np.full((1, 512), 1 / np.sqrt(512), dtype=np.float32)     # a unit vector, as CLAP's are
    with conn.cursor() as cur:
        track = _track(cur)
        cd = _source(cur, track, OTHER, bit_depth=16)
        _embedding(cur, track, cd)
        same = _source(cur, track, NEAR, bit_depth=None, lossless=False, material_of=None)
        other = _source(cur, track, FP, bit_depth=None, lossless=False, duration=300)
        cur.execute("UPDATE analysis_sources SET material_of = %s WHERE id = %s", (cd, same))
    def persist(sid):
        ok = generator._persist_analysis(session, track, model, [0], vec, vec[0], sid)
        session.commit()
        return ok
    assert persist(same) is False                         # one material: the CD's stays
    assert persist(other) is True                         # another material: the elected file's
    with conn.cursor() as cur:
        cur.execute("SELECT analysis_source_id FROM embeddings WHERE track_id = %s", (track,))
        assert cur.fetchone() == (other,)


def test_the_passs_grid_replaces_a_peers_grid_of_another_model_and_no_own_one(conn, session):
    """As an import's (SYNC-SEAL-2, 2026-12-21): the pass's grid replaces a
    peer's grid of another model, which nobody holds; a grid of this node's
    own analysis in another model stays."""
    import types

    import numpy as np
    generator = embeddings.AudioEmbeddingGenerator.__new__(embeddings.AudioEmbeddingGenerator)
    model = types.SimpleNamespace(id=MODEL, name=rs.SEGMENT_MODEL_NAME)
    vec = np.full((1, 512), 1 / np.sqrt(512), dtype=np.float32)
    second, third = sync_client.model_uuid("clap-2"), sync_client.model_uuid("clap-3")
    with conn.cursor() as cur:
        cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES "
                    "(%s, 'clap-2', 512), (%s, 'clap-3', 512)", (second, third))
        track = _track(cur)
        taken, mine = _source(cur, track, OTHER, imported=True), _source(cur, track, NEAR)
        for model_id, source in ((second, taken), (third, mine)):
            cur.execute("""INSERT INTO embeddings (track_id, model_id, vector, analysis_source_id)
                           VALUES (%s, %s, %s::vector, %s)""",
                        (track, model_id, "[" + ",".join(["0.03"] * 512) + "]", source))
        own = _source(cur, track, FP)
    assert generator._persist_analysis(session, track, model, [0], vec, vec[0], own) is True
    session.commit()
    with conn.cursor() as cur:
        cur.execute("SELECT model_id::text, analysis_source_id FROM embeddings WHERE track_id = %s",
                    (track,))
        assert set(cur.fetchall()) == {(MODEL, own), (third, mine)}


def test_an_owned_tracks_unlinked_grid_is_held_and_a_phantoms_is_a_gap(conn):
    with conn.cursor() as cur:
        owned, phantom = _track(cur, "owned"), _track(cur, "phantom")
        _file(cur, owned, "/music/a.flac")
        for t in (owned, phantom):
            _embedding(cur, t, None)                      # a legacy grid, its source gone
        cur.execute(f"""SELECT u::text FROM unnest(%s::uuid[]) u
                         WHERE {sync_queries._LACKS['segments'].format(t='u')}""",
                    ([owned, phantom],))
        assert cur.fetchall() == [(phantom,)]


def test_the_holdings_filter_and_the_announce_tail_name_only_held_analysis(
        conn, scratch_dsn, session):
    with conn.cursor() as cur:
        shed, sealed = _track(cur, "shed"), _track(cur, "sealed")
        for t in (shed, sealed):
            artist = str(uuid.uuid4())
            cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (artist, t))
            cur.execute("INSERT INTO track_artists (track_id, artist_id, role) "
                        "VALUES (%s, %s, 'primary')", (t, artist))
        payloads = {t: _payloads(conn, t, FP)[0] for t in (shed, sealed)}
    for t in (shed, sealed):
        assert _import(scratch_dsn, "segments", payloads[t]) == 1
    identity._shed_track_seals(session, shed)
    session.commit()
    held = {r["track_id"] for r in sync_queries.db_query(conn, sync_queries._HOLDINGS_TRACKS_SQL)}
    assert held == {sealed}
    tail = sync_queries.db_query(conn, sync_queries.ANNOUNCE_TAIL_SQL, [10])
    cur = conn.cursor()
    cur.execute("SELECT artist_id::text FROM track_artists WHERE track_id = %s", (sealed,))
    assert [r["artist_uuid"] for r in tail] == [cur.fetchone()[0]]


def test_a_print_longer_than_fpcalcs_window_can_make_is_dropped_at_the_gate(conn, scratch_dsn):
    """A certified peer's crafted print: refused before it is read — a decode
    of it, and every later registration's, would cost the peer surface's
    thread seconds."""
    import time
    with conn.cursor() as cur:
        track = _track(cur)
        huge = encode(noise(material.MAX_ITEMS * 40, 7))
        segments, features = _payloads(conn, track, huge)
    t = time.perf_counter()
    assert _import(scratch_dsn, "segments", segments) == 0
    assert _import(scratch_dsn, "audio_features", features) == 0
    assert time.perf_counter() - t < 2
    with conn.cursor() as cur:
        assert _rows(cur, track) == []


def test_a_root_held_for_a_new_row_follows_a_merge_that_moved_or_dropped_it(conn, session):
    with conn.cursor() as cur:
        track = _track(cur)
        root = _source(cur, track, FP)
        member = _source(cur, track, NEAR)
        other = _source(cur, track, OTHER)
        cur.execute("UPDATE analysis_sources SET material_of = %s WHERE id = %s", (other, root))
    assert provenance._held_root(session, member) == member          # still a root
    assert provenance._held_root(session, root) == other              # joined another group
    session.rollback()
    with conn.cursor() as cur:
        cur.execute("DELETE FROM analysis_sources WHERE id = %s", (member,))
    assert provenance._held_root(session, member) is None             # gone: a root of its own
    session.rollback()



# -- The gate: a record keyed by the declaration its seal binds ------------------

def _sealed_features(track, fp, duration, *, signer=AUTHOR, **values) -> dict:
    """An author's sealed features item for `track`, in a pull answer of its
    own, with whatever values the author signed."""
    from tests.p2p.sealed_records import STAMPED_AT
    from tests.p2p.test_witness import AUTHORITY
    item = {c: None for c in rs.FEATURE_ORDER}
    item.update(bpm=120.5, energy=0.25)
    item.update(values)
    author = pub(signer)
    sig = rs.sign(rs.features_payload(author, track, fp, duration, 2,
                                      rs.blake2b_hex(rs.canonical_features_blob(item))), signer)
    root, [proof] = rs.merkle_tree([rs.record_leaf(sig)])
    ip_hash = str(uuid.uuid4())
    item.update(track_uuid=track, analysis_version=2, author_pubkey=author, signature=sig,
                batch_root=root, merkle_proof=proof,
                provenance={"chromaprint": fp, "duration_seconds": duration,
                            "grid_version": rs.GRID_VERSION, "is_lossless": True})
    return {"category": "audio_features", "items": [item], "batches": {root: {
        "author_pubkey": author, "worker_date": STAMPED_AT, "ip_hash": ip_hash,
        "worker_sig": AUTHORITY.sign(rs.timestamp_payload(root, STAMPED_AT, ip_hash)).hex(),
        "authority": ISSUER, "timestamp_version": 2}}}


def _merged(*payloads) -> dict:
    out = {"category": payloads[0]["category"], "items": [], "batches": {}}
    for p in payloads:
        out["items"] += p["items"]
        out["batches"].update(p["batches"])
    return out


@pytest.mark.parametrize("field,value", [
    ("duration_seconds", "240"),          # a relay's text: the seal still reads it as 240
    ("duration_seconds", 240.0),
    ("duration_seconds", True),
    ("chromaprint", 123),
    ("chromaprint", None),
])
def test_a_features_item_whose_declaration_is_mistyped_is_dropped_and_its_batch_kept(
        conn, scratch_dsn, field, value):
    with conn.cursor() as cur:
        bad, good = _track(cur, "bad"), _track(cur, "good")
    tampered = _sealed_features(bad, FP, 240)
    tampered["items"][0]["provenance"][field] = value
    assert _import(scratch_dsn, "audio_features",
                   _merged(tampered, _sealed_features(good, FP, 240))) == 1
    with conn.cursor() as cur:
        cur.execute("SELECT a.track_id::text, s.duration_seconds, s.grid_version "
                    "FROM audio_features a JOIN analysis_sources s ON s.id = a.analysis_source_id")
        assert cur.fetchall() == [(good, 240, rs.GRID_VERSION)]


@pytest.mark.parametrize("grid", [None, 2, "1"])
def test_a_features_items_grid_is_ignored_and_the_row_takes_this_builds(conn, scratch_dsn, grid):
    """No features seal binds the grid: a newer node's features land here,
    and none can move the row a segment seal binds."""
    with conn.cursor() as cur:
        track = _track(cur)
    payload = _sealed_features(track, FP, 240)
    payload["items"][0]["provenance"]["grid_version"] = grid
    assert _import(scratch_dsn, "audio_features", payload) == 1
    with conn.cursor() as cur:
        cur.execute("SELECT grid_version FROM analysis_sources WHERE track_id = %s", (track,))
        assert cur.fetchone() == (rs.GRID_VERSION,)


def test_a_bundle_of_another_grid_is_refused(conn, scratch_dsn):
    with conn.cursor() as cur:
        track = _track(cur)
        segments, _f = _payloads(conn, track, FP)
    segments["items"][0]["provenance"]["grid_version"] = 2
    assert _import(scratch_dsn, "segments", segments) == 0


def test_a_relay_cannot_move_an_honest_grid_onto_another_grid_version(conn, scratch_dsn):
    """Probe P2: a features item set to grid 2 for a track this node lacks
    would have made the imported row grid 2, and the author's honest
    segments of the same declaration were then served at grid 2 and failed
    at every receiver."""
    with conn.cursor() as cur:
        track = _track(cur)
        segments, features = _payloads(conn, track, FP, duration=240)
    features["items"][0]["provenance"]["grid_version"] = 2
    assert _import(scratch_dsn, "audio_features", features) == 1    # its grid ignored
    assert _import(scratch_dsn, "segments", segments) == 1
    served = sync_queries.pull_segments(conn, [track])
    assert served["items"][0]["provenance"]["grid_version"] == rs.GRID_VERSION
    with conn.cursor() as cur:
        for table in ("embeddings", "audio_features", "analysis_sources"):
            cur.execute(f"DELETE FROM {table} WHERE track_id = %s", (track,))
    assert _import(scratch_dsn, "segments", served) == 1          # the next node takes it


def test_a_value_the_database_refuses_drops_its_item_not_its_batch(conn, scratch_dsn):
    """A certified author's crafted features — a tempo that is text, a key
    no scale has — seal and verify, then fail the row's types: that item
    goes, the rest of the batch lands."""
    with conn.cursor() as cur:
        a, b, good = _track(cur, "a"), _track(cur, "b"), _track(cur, "good")
    payload = _merged(_sealed_features(a, FP, 240, bpm="fast"),
                      _sealed_features(b, FP, 240, key="H"),
                      _sealed_features(good, FP, 240))
    assert _import(scratch_dsn, "audio_features", payload) == 1
    with conn.cursor() as cur:
        cur.execute("SELECT track_id::text FROM audio_features")
        assert cur.fetchall() == [(good,)]


def test_a_bundle_whose_model_is_no_uuid_drops_alone(conn, scratch_dsn):
    with conn.cursor() as cur:
        bad, good = _track(cur, "bad"), _track(cur, "good")
        bundles = {t: _payloads(conn, t, FP)[0] for t in (bad, good)}
    item = bundles[bad]["items"][0]
    item["model_uuid"] = "not a uuid"
    assert _import(scratch_dsn, "segments", _merged(bundles[bad], bundles[good])) == 1
    with conn.cursor() as cur:
        cur.execute("SELECT track_id::text FROM embeddings")
        assert cur.fetchall() == [(good,)]


def test_the_importers_write_to_an_existing_row_takes_no_key_lock(conn, scratch_dsn):
    """Probe P5: the no-op on a conflict writes no key column, so an import
    never waits for a registration holding the row as a root."""
    with conn.cursor() as cur:
        track = _track(cur)
        imported = _source(cur, track, FP, imported=True)
    holder = psycopg2.connect(scratch_dsn)
    other = psycopg2.connect(scratch_dsn)
    try:
        with holder.cursor() as hc:
            hc.execute("SELECT material_of FROM analysis_sources WHERE id = %s FOR KEY SHARE",
                       (imported,))
        with other.cursor() as oc:
            oc.execute("SET lock_timeout = '300ms'")
            mapped = sync_client.SyncClient._upsert_analysis_sources(oc, [{
                "track_uuid": track, "provenance": {"chromaprint": FP, "duration_seconds": 240,
                                                    "grid_version": 1, "is_lossless": True}}])
        assert mapped == {(track, FP, 240): imported}
        other.rollback()
    finally:
        holder.rollback()
        holder.close()
        other.close()


# -- Groups: the bound never chains, a merge keeps copies apart ----------------

def test_a_registration_never_joins_a_root_beyond_the_duration_bound_through_a_member(
        conn, session, prints):
    """Probe P6: 244 s joined a 240 s root through a 242 s member and skipped
    on the 240 s analysis."""
    with conn.cursor() as cur:
        track = _track(cur)
        root = _source(cur, track, FP, duration=240)
        _embedding(cur, track, root)
        _source(cur, track, FP, imported=True, duration=242, material_of=root)
        mf = _file(cur, track, "/music/a.flac", duration=244)
    prints["/music/a.flac"] = FP
    sid = _register(session, conn, track, mf)
    with conn.cursor() as cur:
        cur.execute("SELECT material_of FROM analysis_sources WHERE id = %s", (sid,))
        assert cur.fetchone() == (None,)
    assert not provenance.held_in_group(session, sid, "embeddings", model_id=MODEL)


def test_a_merged_lossy_streams_features_never_stand_for_the_targets_cd(conn, session):
    """Probe P9: the stream's row of the CD's declaration was a duplicate,
    its features landed under the CD's row, and the features pass was never
    pending for the CD."""
    with conn.cursor() as cur:
        old, new = _track(cur, "old"), _track(cur, "new")
        stream = _source(cur, old, FP, provider="lossy-test", lossless=False, bit_depth=None)
        _features(cur, old, stream)
        cd = _file(cur, new, "/music/a.flac", bit_depth=16)
        own = _source(cur, new, FP, media_file=cd)
        _embedding(cur, new, own)
    _merge(session, old, new)
    with conn.cursor() as cur:
        assert [(r[0], r[2]) for r in _rows(cur, new)] == [(stream, own), (own, None)]
        cur.execute("SELECT analysis_source_id FROM audio_features WHERE track_id = %s", (new,))
        assert cur.fetchone() == (stream,)
    assert _pending(session, new, FEATURES)


def test_the_join_of_rows_registered_before_the_groups(conn, session):
    """For the analysis records' cutover: a track's existing rows join by the rule, in id
    order; a track of one row is not read; a re-run joins nothing."""
    with conn.cursor() as cur:
        track, alone = _track(cur), _track(cur)
        cd = _source(cur, track, FP)
        mp3 = _source(cur, track, NEAR, bit_depth=None, lossless=False)
        edit = _source(cur, track, FP, duration=205)
        other = _source(cur, track, OTHER)
        _source(cur, alone, FP)
    assert provenance.join_existing_rows(session) == 1
    assert provenance.join_existing_rows(session, track_ids=[track]) == 0
    session.commit()
    with conn.cursor() as cur:
        assert {r[0]: r[2] for r in _rows(cur, track)} == {cd: None, mp3: cd, edit: None,
                                                           other: None}


def test_a_new_imported_row_follows_its_root_through_a_concurrent_merge(conn, scratch_dsn,
                                                                        monkeypatch):
    """The root the rule chose is re-read under a hold: one a merge dropped
    leaves the new row a root of its own, one it re-rooted hands over its
    root."""
    with conn.cursor() as cur:
        track = _track(cur)
        gone = _source(cur, track, OTHER)
        moved = _source(cur, track, NEAR)
        root = _source(cur, track, encode(noise(950, 9)))
        cur.execute("UPDATE analysis_sources SET material_of = %s WHERE id = %s", (root, moved))
        cur.execute("DELETE FROM analysis_sources WHERE id = %s", (gone,))
    for chosen, expected in ((gone, None), (moved, root)):
        monkeypatch.setattr(sync_client.material, "root_among", lambda *a, c=chosen: c)
        c = psycopg2.connect(scratch_dsn)
        try:
            with c.cursor() as cur:
                cur.execute("INSERT INTO analysis_sources (track_id, chromaprint, imported, "
                            "duration_seconds) VALUES (%s, %s, true, %s) RETURNING id",
                            (track, FP, 200 + chosen))
                sid = cur.fetchone()[0]
                sync_client.SyncClient._join_groups(cur, [(sid, track)])
                cur.execute("SELECT material_of FROM analysis_sources WHERE id = %s", (sid,))
                assert cur.fetchone() == (expected,)
            c.commit()
        finally:
            c.close()


# -- Streams: rows of their own, replaced at the saves -------------------------

def test_a_better_stream_of_one_declaration_deletes_nothing_and_its_save_replaces(
        conn, session, prints):
    """Probe P4: the registration commits alone (streaming/enrichment.py)
    before the analysis runs; it used to delete the lesser stream's features
    in that commit. Now it is a row of its own, the features stay until the
    better stream's save replaces them, and a lesser stream's save never does."""
    from audio_analysis import save_features
    with conn.cursor() as cur:
        track = _track(cur)
        lossy = _source(cur, track, FP, provider="lossy-test", lossless=False, bit_depth=None)
        _features(cur, track, lossy)
    prints.update(stream=FP, stream_dur=240)
    better = provenance.create_stream_source(session, track, SPOOLED, "lossless-test", True,
                                             ("audio_features",))
    session.commit()
    with conn.cursor() as cur:
        assert better != lossy
        assert _linked(cur, track) == {"features": False}
    save_features(session, track, {"bpm": 97.0}, better)
    session.commit()
    with conn.cursor() as cur:
        cur.execute("SELECT bpm, analysis_source_id FROM audio_features WHERE track_id = %s",
                    (track,))
        assert cur.fetchone() == (97.0, better)
    save_features(session, track, {"bpm": 96.0}, lossy)
    session.commit()
    with conn.cursor() as cur:
        cur.execute("SELECT bpm FROM audio_features WHERE track_id = %s", (track,))
        assert cur.fetchone() == (97.0,)


def test_a_lesser_lossless_stream_of_one_declaration_is_already_held(conn, session, prints,
                                                                    monkeypatch):
    """Probe P7: a 24-bit stream over a 16-bit stream's row got the row back
    and went on to the GPU."""
    with conn.cursor() as cur:
        track = _track(cur)
        cd = _source(cur, track, FP, provider="lossless-test", bit_depth=16)
        _features(cur, track, cd)
    monkeypatch.setattr(provenance, "_probe_audio", lambda path: (96000, 24, 240))
    prints.update(stream=FP)
    assert provenance.create_stream_source(session, track, SPOOLED, "lossless-test", True,
                                           ("audio_features",)) is None
    session.rollback()


# -- The registration's race ---------------------------------------------------

def test_a_registration_that_loses_its_insert_to_another_takes_the_others_row(
        conn, session, prints, monkeypatch):
    real = provenance._INSERT_SQL
    from sqlalchemy import text
    raced = text("WITH ins AS (" + str(real).strip() + ") SELECT NULL::int")
    with conn.cursor() as cur:
        track = _track(cur)
        mf = _file(cur, track, "/music/a.flac")
    prints["/music/a.flac"] = FP
    monkeypatch.setattr(provenance, "_INSERT_SQL", raced)      # it inserts, then says nothing
    sid = _register(session, conn, track, mf)
    with conn.cursor() as cur:
        assert [r[0] for r in _rows(cur, track)] == [sid]
    monkeypatch.setattr(provenance, "_INSERT_SQL", text("SELECT NULL::int"))
    with conn.cursor() as cur:
        other = _track(cur)
        mf2 = _file(cur, other, "/music/b.flac")
    prints["/music/b.flac"] = FP
    with pytest.raises(RuntimeError, match="changed under two registrations"):
        _register(session, conn, other, mf2)
    session.rollback()


# -- Held: the holdings version, a file no pass reads --------------------------

def test_the_holdings_version_moves_with_a_shed(conn, scratch_dsn, session):
    with conn.cursor() as cur:
        track = _track(cur)
        segments, _f = _payloads(conn, track, FP)
    assert _import(scratch_dsn, "segments", segments) == 1
    before = sync_queries.holdings_version(conn)
    identity._shed_track_seals(session, track)
    session.commit()
    assert sync_queries.holdings_version(conn) != before


def test_an_unlinked_grid_is_held_beside_an_elected_file_away_or_not_and_a_gap_at_an_hqplayer(
        conn):
    """Away is never gone (ROOT-1): the pass reads the file once it is back.
    A track only an HQPlayer's library holds has no file a pass reads."""
    with conn.cursor() as cur:
        away, here, hqp = _track(cur, "away"), _track(cur, "here"), _track(cur, "hqp")
        a = _file(cur, away, "/music/away.flac")
        cur.execute("UPDATE album_variants SET absent_since = now() WHERE id = "
                    "(SELECT album_variant_id FROM media_files WHERE id = %s)", (a,))
        _file(cur, here, "/music/here.flac")
        cur.execute("INSERT INTO hqp_endpoints (name) VALUES ('box') RETURNING id")
        endpoint = cur.fetchone()[0]
        album = str(uuid.uuid4())
        cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'LP')", (album,))
        cur.execute("INSERT INTO album_variants (album_id, directory_path, location, "
                    "hqp_endpoint_id) VALUES (%s, '/hqp', 'hqplayer', %s) RETURNING id",
                    (album, endpoint))
        cur.execute("INSERT INTO hqp_library_files (track_id, album_variant_id, hqp_path) "
                    "VALUES (%s, %s, '/hqp/a.flac')", (hqp, cur.fetchone()[0]))
        for t in (away, here, hqp):
            _embedding(cur, t, None)
        cur.execute(f"""SELECT u::text FROM unnest(%s::uuid[]) u
                         WHERE {sync_queries._LACKS['segments'].format(t='u')}""",
                    ([away, here, hqp],))
        assert cur.fetchall() == [(hqp,)]
        cur.execute("TRUNCATE hqp_endpoints CASCADE")


def _crafted_bundle(track, model_uuid, model_name, vectors, signer=AUTHOR, fp=FP, duration=240):
    """A certified author's bundle, sealed as it is: whatever the vectors and
    the model, the seal verifies."""
    import base64
    from tests.p2p.sealed_records import STAMPED_AT
    from tests.p2p.test_witness import AUTHORITY
    author = pub(signer)
    raws = [rs.vector_to_bytes(v) for v in vectors]
    sigs = [rs.sign(rs.segment_payload(author, track, fp, duration, model_uuid, i,
                                       rs.vector_hash(raw), grid_version=rs.GRID_VERSION), signer)
            for i, raw in enumerate(raws)]
    root, proofs = rs.merkle_tree([rs.record_leaf(sig) for sig in sigs])
    ip_hash = str(uuid.uuid4())
    item = {"track_uuid": track, "model_uuid": model_uuid, "model_name": model_name,
            "analysis_version": 2,
            "provenance": {"chromaprint": fp, "duration_seconds": duration,
                           "grid_version": rs.GRID_VERSION, "is_lossless": True},
            "segments": [{"i": i, "v": base64.b64encode(raw).decode(), "signature": sig,
                          "author_pubkey": author, "batch_root": root, "proof": proof}
                         for i, (raw, sig, proof) in enumerate(zip(raws, sigs, proofs))]}
    return {"category": "segments", "items": [item], "batches": {root: {
        "author_pubkey": author, "worker_date": STAMPED_AT, "ip_hash": ip_hash,
        "worker_sig": AUTHORITY.sign(rs.timestamp_payload(root, STAMPED_AT, ip_hash)).hex(),
        "authority": ISSUER, "timestamp_version": 2}}}


def _unit_vector(dim, seed) -> list:
    """A unit vector float32 keeps a unit vector."""
    import numpy as np
    v = np.array([(seed * 31 + i) % 101 + 1 for i in range(dim)], dtype=np.float64)
    return [float(x) for x in np.asarray(v / np.linalg.norm(v), dtype=np.float32)]


@pytest.mark.parametrize("craft", ["long_name", "mixed_dims"])
def test_a_bundle_no_column_can_hold_drops_alone(conn, scratch_dsn, craft):
    """A model name longer than its column (its model id the name's), a
    segment of another dimension than vector(512) beside a unit one: sealed
    as they are, so neither the model-id rule, the unit norm nor the seal
    stops them first — only the gate's bounds, before the model upsert and
    the mean, which run for the page."""
    with conn.cursor() as cur:
        bad, good = _track(cur, "bad"), _track(cur, "good")
        good_bundle = _payloads(conn, good, FP)[0]
    if craft == "long_name":
        name = "m" * (sync_client.MODEL_NAME_CHARS + 1)
        crafted = _crafted_bundle(bad, sync_client.model_uuid(name), name, [_unit_vector(512, 1)])
    else:
        crafted = _crafted_bundle(bad, MODEL, rs.SEGMENT_MODEL_NAME,
                                  [_unit_vector(512, 1), _unit_vector(256, 2)])
    assert _import(scratch_dsn, "segments", _merged(crafted, good_bundle)) == 1
    with conn.cursor() as cur:
        cur.execute("SELECT track_id::text FROM embeddings")
        assert cur.fetchall() == [(good,)]


@pytest.mark.parametrize("category", ["segments", "audio_features"])
def test_an_upper_case_track_uuid_drops_its_item_alone(conn, scratch_dsn, category):
    """Probe P5: it passed the gate, missed the source map and rolled back
    the whole envelope, honest items with it."""
    with conn.cursor() as cur:
        bad, good = _track(cur, "bad"), _track(cur, "good")
    if category == "segments":
        payloads = [_payloads(conn, t, FP)[0] for t in (bad, good)]
    else:
        payloads = [_sealed_features(t, FP, 240) for t in (bad, good)]
    payloads[0]["items"][0]["track_uuid"] = bad.upper()
    assert _import(scratch_dsn, category, _merged(*payloads)) == 1
    with conn.cursor() as cur:
        cur.execute("SELECT track_id::text FROM embeddings UNION ALL "
                    "SELECT track_id::text FROM audio_features")
        assert cur.fetchall() == [(good,)]


@pytest.mark.parametrize("values", [dict(key="C\x00"), dict(bpm=[120]), dict(bpm={"a": 1}),
                                    dict(mode="minor\x00"), dict(energy=float("inf"))])
def test_a_sealed_value_its_column_cannot_take_drops_its_item_alone(conn, scratch_dsn, values):
    """Probe P7: a NUL, a list or an object where a number goes raised past
    the savepoints and failed the batch; the gate types every field from
    FEATURE_FIELDS."""
    with conn.cursor() as cur:
        bad, good = _track(cur, "bad"), _track(cur, "good")
    payload = _merged(_sealed_features(bad, FP, 240, **values), _sealed_features(good, FP, 240))
    assert _import(scratch_dsn, "audio_features", payload) == 1
    with conn.cursor() as cur:
        cur.execute("SELECT track_id::text FROM audio_features")
        assert cur.fetchall() == [(good,)]


def test_the_gates_field_table_is_the_features_records_own():
    assert list(sync_client.FEATURE_FIELDS) == rs.FEATURE_ORDER


@pytest.mark.parametrize("broken", ["worker_date", "ip_hash"])
def test_a_malformed_batch_entry_is_no_valid_batch(conn, scratch_dsn, broken):
    with conn.cursor() as cur:
        bad, good = _track(cur, "bad"), _track(cur, "good")
    crafted = _sealed_features(bad, FP, 240)
    del next(iter(crafted["batches"].values()))[broken]
    assert _import(scratch_dsn, "audio_features",
                   _merged(crafted, _sealed_features(good, FP, 240))) == 1


def test_a_dropped_items_savepoint_is_released(scratch_dsn):
    """Probe P6: a rolled-back savepoint stayed on the stack, one per drop."""
    c = psycopg2.connect(scratch_dsn)
    try:
        with c.cursor() as cur:
            for _ in range(3):
                assert not sync_client._item_write(cur, "probe", "x" * 8,
                                                   lambda: cur.execute("SELECT 1/0"))
            with pytest.raises(psycopg2.errors.InvalidSavepointSpecification):
                cur.execute("RELEASE SAVEPOINT import_item")
    finally:
        c.rollback()
        c.close()


class _Counting(psycopg2.extensions.cursor):
    """A cursor that counts the savepoints it is asked to open."""
    savepoints = 0

    def execute(self, sql, params=None):
        if isinstance(sql, str) and sql.startswith("SAVEPOINT"):
            type(self).savepoints += 1
        return super().execute(sql, params)


def test_a_page_is_written_under_one_savepoint_and_item_by_item_only_when_refused(scratch_dsn):
    """Not one subtransaction per item: past 64 in one transaction the
    session's cache of them overflows and every concurrent snapshot pays."""
    c = psycopg2.connect(scratch_dsn)
    try:
        with c.cursor(cursor_factory=_Counting) as cur:
            cur.execute("CREATE TEMP TABLE page_probe (v int CHECK (v > 0))")
            items = [{"track_uuid": f"{n:08d}", "v": n + 1} for n in range(100)]

            def one(it):
                cur.execute("INSERT INTO page_probe VALUES (%s)", (it["v"],))

            def page():
                for it in items:
                    one(it)
            _Counting.savepoints = 0
            assert sync_client._page_write(cur, "probe", items, page, one) == 100
            assert _Counting.savepoints == 1
            items[50]["v"] = -1
            cur.execute("DELETE FROM page_probe")
            _Counting.savepoints = 0
            assert sync_client._page_write(cur, "probe", items, page, one) == 99
            assert _Counting.savepoints == 1 + 100
            cur.execute("SELECT count(*) FROM page_probe")
            assert cur.fetchone() == (99,)
    finally:
        c.rollback()
        c.close()


# -- The features saves keep a better copy's features (round 3) ---------------

def _passes(monkeypatch, features=None, tagger=None):
    """The two analysis passes with their models stood in for: every decode
    twenty seconds of silence, CLAP one unit vector, librosa `features`, the
    tagger `tagger`."""
    import notary
    import numpy as np
    monkeypatch.setattr(provenance, "fingerprinter",
                        lambda: provenance.Fingerprinter("ok", "/usr/bin/fpcalc"))
    monkeypatch.setattr(provenance, "reanalyze_imported", lambda: False)
    monkeypatch.setattr(notary, "wake", lambda reason: None)
    import analysis_pace
    monkeypatch.setattr(analysis_pace, "available_memory_gb", lambda: 64.0)   # any track fits
    silence = lambda *a: np.zeros(48000 * 20, dtype=np.float32)   # noqa: E731
    vec = np.full(512, 1 / np.sqrt(512), dtype=np.float32)
    gen = embeddings.AudioEmbeddingGenerator
    monkeypatch.setattr(gen, "load_model", lambda self: None)
    monkeypatch.setattr(gen, "_load_audio", lambda self, path, *a: silence())
    monkeypatch.setattr(gen, "_compute_segments", lambda self, audio: ([0], np.stack([vec]), vec))
    monkeypatch.setattr(audio_analysis.AudioAnalyzer, "features_from_array",
                        lambda self, audio, sr=48000: dict(features or {"bpm": 77.0, "energy": 0.5}))
    monkeypatch.setattr(audio_analysis, "load_full_track_48k", silence)
    monkeypatch.setattr(audio_analysis.AudioAnalyzer, "load_model", lambda self: tagger)
    return types.SimpleNamespace(
        sonic=lambda track, force=False: gen(model_name=rs.SEGMENT_MODEL_NAME, device="cpu").sonic_pass(
            force=force, track_ids=[uuid.UUID(track)]),
        instruments=lambda track, force=False: audio_analysis.AudioAnalyzer(
            device="cpu").instrument_pass(force=force, track_ids=[uuid.UUID(track)]))


def _cd_analysed_then_a_24_bit_copy_elected(conn, session, prints):
    with conn.cursor() as cur:
        track = _track(cur)
        cd = _file(cur, track, "/music/cd.flac", bit_depth=16)
    prints.update({"/music/cd.flac": FP, "/music/hr.flac": NEAR})
    row = _register(session, conn, track, cd)
    with conn.cursor() as cur:
        _embedding(cur, track, row)
        _features(cur, track, row)
        cur.execute("DELETE FROM media_files WHERE id = %s", (cd,))
        _file(cur, track, "/music/hr.flac", bit_depth=24)
    return track, row


@pytest.mark.parametrize("force", [True, False])
def test_the_features_pass_keeps_a_better_copys_features_as_the_embedding_save_does(
        conn, session, prints, monkeypatch, force):
    """Probes P3 and P3b: the CD's analysis, the CD gone, a 24-bit copy
    elected (unforced: once a relink's fpcalc missed it). The features pass
    replaced the CD's features while the embedding save refused the same
    replacement — the two kinds described two copies. Now both keep the CD's."""
    track, cd_row = _cd_analysed_then_a_24_bit_copy_elected(conn, session, prints)
    if not force:
        _relinking(monkeypatch)
        prints.pop("/music/hr.flac")
        assert provenance.relink_returned_files([track]) == 0      # cached as unmatched
        prints["/music/hr.flac"] = NEAR
    stats = _passes(monkeypatch).sonic(track, force=force)
    assert (stats["success"], stats["skipped"]) == (0, 1)
    with conn.cursor() as cur:
        cur.execute("""SELECT (SELECT analysis_source_id FROM embeddings WHERE track_id = %(t)s),
                              (SELECT analysis_source_id FROM audio_features WHERE track_id = %(t)s),
                              (SELECT bpm FROM audio_features WHERE track_id = %(t)s)""",
                    {"t": track})
        assert cur.fetchone() == (cd_row, cd_row, 99.0)



# -- Both records' saves, and the seal a save from another copy sheds ---------

_FEATURES = {"bpm": 120.5, "key": "A", "mode": "minor", "key_confidence": 0.81, "energy": 0.25,
             "energy_db": -14.2, "brightness": 0.1234, "dynamic_range_db": 11.0,
             "zero_crossing_rate": 0.051234}


_VERSIONS = {"instruments": rs.INSTRUMENTS_ANALYSIS_VERSION, "features": rs.FEATURES_ANALYSIS_VERSION}


def _record_payload(kind, track, duration, values, version=2):
    if kind == "instruments":
        return rs.instruments_payload(pub(NODE), track, FP, duration, version, rs.blake2b_hex(
            rs.canonical_instruments_blob(values)))
    return rs.features_payload(pub(NODE), track, FP, duration, version, rs.blake2b_hex(
        rs.canonical_features_blob(values)))


@pytest.mark.parametrize("kind,values", [("instruments", {"piano": 0.62}), ("instruments", {}),
                                         ("features", _FEATURES)])
def test_a_record_saved_unchanged_from_another_copy_takes_a_seal_of_its_new_row(
        conn, session, scratch_dsn, monkeypatch, kind, values):
    """Probe P1 of the first review: a lossless stream's record, sealed
    under the stream's row (240 s), saved again unchanged from the owned
    file's row (241 s), kept the stream's seal — served under the file's
    declaration it verified nowhere, and sign() never took it again. The link
    is part of what the seal binds (the guards): it goes, no peer is served
    the record unsealed, and sign() seals it under the row it links to."""
    monkeypatch.setattr(p2p_identity, "_signing_key_cache", NODE)
    table = "track_instruments" if kind == "instruments" else "audio_features"
    with conn.cursor() as cur:
        track = _track(cur)
        stream = _source(cur, track, FP, provider="lossless-test", duration=240)
        owned = _source(cur, track, FP, duration=241)
        version = _VERSIONS[kind]                   # the save's: the link alone is another
        sig = rs.sign(_record_payload(kind, track, 240, values, version), NODE)
        if kind == "instruments":
            cur.execute("""INSERT INTO track_instruments (track_id, instruments, analysis_source_id,
                                                          analysis_version, author_pubkey, signature)
                           VALUES (%s, %s, %s, %s, %s, %s)""",
                        (track, psycopg2.extras.Json(values), stream, version, pub(NODE), sig))
        else:
            cur.execute(f"""INSERT INTO audio_features (track_id, {", ".join(rs.FEATURE_ORDER)},
                                                        analysis_source_id, analysis_version,
                                                        author_pubkey, signature)
                            VALUES (%s, {", ".join(["%s"] * len(rs.FEATURE_ORDER))}, %s, %s, %s, %s)""",
                        (track, *(values[k] for k in rs.FEATURE_ORDER), stream, version, pub(NODE), sig))
    save = audio_analysis.save_instruments if kind == "instruments" else audio_analysis.save_features
    assert save(session, track, dict(values), owned)
    session.commit()
    with conn.cursor() as cur:
        cur.execute(f"SELECT analysis_source_id, signature FROM {table} WHERE track_id = %s",
                    (track,))
        assert cur.fetchone() == (owned, None)
    pull = sync_queries.pull_instruments if kind == "instruments" else sync_queries.pull_audio_features
    assert pull(conn, [track])["items"] == []
    assert _sign(scratch_dsn) == 1
    with conn.cursor() as cur:
        cur.execute(f"SELECT author_pubkey, signature FROM {table} WHERE track_id = %s", (track,))
        author, signed = cur.fetchone()
    assert author == pub(NODE) and rs.verify(
        _record_payload(kind, track, 241, values, version), signed, author)


class _Tagger:
    """The instrument tagger, its scores stated; None, it fails on the track."""

    def __init__(self, scores):
        self.scores = scores

    def tag_full_track(self, audio):
        if self.scores is None:
            raise RuntimeError("the tagger failed on this track")
        return dict(self.scores)


@pytest.mark.parametrize("scores", [{"piano": 0.62, "organ": 0.011}, {}, None])
def test_the_passes_save_the_instruments_beside_the_features_under_one_row(
        conn, prints, monkeypatch, scores):
    """The tagger's scores are a record of their own, saved by the
    instrument pass under the file's row the sonic pass registered, at the
    tagger's methodology; a tagger that fails on a track leaves the sonic
    records and no instruments."""
    import ensemble_instruments
    with conn.cursor() as cur:
        track = _track(cur)
        _file(cur, track, "/music/a.flac")
    prints["/music/a.flac"] = FP
    passes = _passes(monkeypatch, tagger=_Tagger(scores))
    sonic = passes.sonic(track)
    assert (sonic["success"], sonic["embeddings"], sonic["features"]) == (1, 1, 1)
    stats = passes.instruments(track)
    tagged = scores is not None
    assert (stats["success"], stats["failed"]) == (int(tagged), int(not tagged))
    with conn.cursor() as cur:
        cur.execute("""SELECT a.analysis_source_id, a.bpm, a.analysis_version, s.media_file_id
                         FROM audio_features a JOIN analysis_sources s ON s.id = a.analysis_source_id
                        WHERE a.track_id = %s""", (track,))
        row, bpm, version, mf = cur.fetchone()
        assert (bpm, version) == (77.0, audio_analysis.ANALYSIS_VERSION) and mf is not None
        cur.execute("SELECT analysis_source_id FROM embeddings WHERE track_id = %s", (track,))
        assert cur.fetchall() == [(row,)]
        cur.execute("""SELECT instruments, analysis_source_id, analysis_version
                         FROM track_instruments WHERE track_id = %s""", (track,))
        assert cur.fetchall() == ([(scores, row, ensemble_instruments.INSTRUMENTS_ANALYSIS_VERSION)]
                                  if tagged else [])


def test_the_instrument_pass_keeps_a_better_copys_instruments_as_the_sonic_pass_its_features(
        conn, session, prints, monkeypatch):
    """Each save replaces its own kind by the rank: a lesser copy's passes
    replace neither record of the better copy."""
    with conn.cursor() as cur:
        track = _track(cur)
        better = _source(cur, track, FP, duration=240, bit_depth=16)
        _features(cur, track, better)
        cur.execute("""INSERT INTO track_instruments (track_id, instruments, analysis_source_id,
                                                      analysis_version)
                       VALUES (%s, '{"piano": 0.5}', %s, 2)""", (track, better))
        _file(cur, track, "/music/lossy.mp3", lossless=False, bit_depth=None)
    prints["/music/lossy.mp3"] = FP
    passes = _passes(monkeypatch, tagger=_Tagger({"kazoo": 0.9}))
    assert passes.sonic(track, force=True)["features"] == 0
    stats = passes.instruments(track, force=True)
    assert (stats["success"], stats["skipped"]) == (0, 1)
    with conn.cursor() as cur:
        cur.execute("SELECT instruments, analysis_source_id FROM track_instruments WHERE track_id = %s",
                    (track,))
        assert cur.fetchone() == ({"piano": 0.5}, better)
        cur.execute("SELECT analysis_source_id FROM audio_features WHERE track_id = %s", (track,))
        assert cur.fetchone() == (better,)


def test_a_streams_analysis_saves_both_records_under_the_streams_row(conn, monkeypatch, tmp_path):
    import ensemble_instruments
    import librosa
    import notary
    import numpy as np
    from routers import settings as settings_router
    from streaming import enrichment

    class Analyzer:
        ensemble = _Tagger({"piano": 0.7})

        def features_from_array(self, audio, sr):
            return {"bpm": 101.0, "energy": 0.4}

    class Embedder:
        def _compute_segments(self, audio):
            return None

        def _get_or_create_embedding_model(self, db):
            return None

    with conn.cursor() as cur:
        track = _track(cur)
        stream = _source(cur, track, FP, provider="lossless-test", duration=60)
    monkeypatch.setattr(librosa, "load",
                        lambda f, sr, mono: (np.zeros(48000 * 60, dtype=np.float32), sr))
    monkeypatch.setattr(provenance, "create_stream_source", lambda *a: stream)
    monkeypatch.setattr(notary, "wake", lambda reason: None)
    monkeypatch.setattr(settings_router, "instruments_on", lambda: True)
    import analysis_pace
    monkeypatch.setattr(analysis_pace, "available_memory_gb", lambda: 64.0)   # any track fits
    enricher = enrichment.PreviewEnricher(tmp_path)
    monkeypatch.setattr(enricher, "_models", lambda sonic, tag: (Embedder(), Analyzer()))
    enricher._enrich(track, b"stream", tmp_path / f"{track}.audio", (60.0,), True, "lossless-test")
    enricher.stop()
    with conn.cursor() as cur:
        cur.execute("""SELECT instruments, analysis_source_id, analysis_version
                         FROM track_instruments WHERE track_id = %s""", (track,))
        assert cur.fetchone() == ({"piano": 0.7}, stream,
                                  ensemble_instruments.INSTRUMENTS_ANALYSIS_VERSION)
        cur.execute("SELECT bpm, analysis_source_id FROM audio_features WHERE track_id = %s",
                    (track,))
        assert cur.fetchone() == (101.0, stream)


# -- sign() seals a record only as it read it ---------------------------------

def _record_row(cur, kind, track, source, values) -> None:
    if kind == "instruments":
        cur.execute("""INSERT INTO track_instruments (track_id, instruments, analysis_source_id,
                                                      analysis_version)
                       VALUES (%s, %s, %s, 2)""", (track, psycopg2.extras.Json(values), source))
    else:
        cur.execute(f"""INSERT INTO audio_features (track_id, {", ".join(rs.FEATURE_ORDER)},
                                                    analysis_source_id, analysis_version)
                        VALUES (%s, {", ".join(["%s"] * len(rs.FEATURE_ORDER))}, %s, 2)""",
                    (track, *(values[k] for k in rs.FEATURE_ORDER), source))


def _save(scratch_dsn, sql, params) -> None:
    """A save committed by another session — a pass of the node's own."""
    other = psycopg2.connect(scratch_dsn)
    other.autocommit = True
    try:
        with other.cursor() as cur:
            cur.execute(sql, params)
    finally:
        other.close()


@pytest.mark.parametrize("kind", ["instruments", "features"])
@pytest.mark.parametrize("change", ["link", "value"])
@pytest.mark.parametrize("order", ["between", "after"])
def test_a_save_racing_sign_leaves_no_seal_over_what_the_record_no_longer_is(
        conn, scratch_dsn, monkeypatch, kind, change, order):
    """Probes P1 and P2 of the second review: sign() read a record and
    signed it, and a save that re-linked it (equal values) or changed a value
    landed before the signature was written — the seal bound the row as it
    had been, no guard could shed a seal that arrived after the change, and
    sign() never took the record again. The write asserts the row version it
    read: such a record stays unsigned and the next pass seals it as it is.
    A save after the write is the guards' (round 1): the seal is shed."""
    monkeypatch.setattr(p2p_identity, "_signing_key_cache", NODE)
    table = "track_instruments" if kind == "instruments" else "audio_features"
    values = {"piano": 0.62} if kind == "instruments" else _FEATURES
    with conn.cursor() as cur:
        track = _track(cur)
        first, second = _source(cur, track, FP, duration=240), _source(cur, track, FP, duration=241)
        _record_row(cur, kind, track, first, values)
    duration, now = 240, values
    if change == "link":
        sql, params, duration = (f"UPDATE {table} SET analysis_source_id = %s WHERE track_id = %s",
                                 (second, track), 241)
    elif kind == "instruments":
        now = {"piano": 0.5}
        sql, params = ("UPDATE track_instruments SET instruments = %s WHERE track_id = %s",
                       (psycopg2.extras.Json(now), track))
    else:
        now = {**_FEATURES, "energy": 0.5}
        sql, params = "UPDATE audio_features SET energy = 0.5 WHERE track_id = %s", (track,)

    def sealed():
        with conn.cursor() as cur:
            cur.execute(f"SELECT author_pubkey, signature FROM {table} WHERE track_id = %s",
                        (track,))
            return cur.fetchone()

    if order == "between":
        real, done = sign_audio._collect_enrichment, []

        def between(*a, **kw):
            if not done:
                _save(scratch_dsn, sql, params)
                done.append(True)
            return real(*a, **kw)

        monkeypatch.setattr(sign_audio, "_collect_enrichment", between)
        assert _sign(scratch_dsn) == 0                            # tried, and left
        monkeypatch.setattr(sign_audio, "_collect_enrichment", real)
        assert done
    else:
        _sign(scratch_dsn)
        author, signed = sealed()
        assert rs.verify(_record_payload(kind, track, 240, values), signed, author)
        _save(scratch_dsn, sql, params)
    assert sealed() == (None, None)
    dict_cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    assert track in sign_audio._pending_tracks(dict_cur, False)
    assert _sign(scratch_dsn) == 1
    author, signed = sealed()
    assert rs.verify(_record_payload(kind, track, duration, now), signed, author)


def test_a_binding_changed_between_signs_read_and_write_is_sealed_as_it_became(
        conn, scratch_dsn, monkeypatch):
    """Probe P7 of the third review: the canon layer kept the read-to-write
    window the records lost — a canon pass changing a row between sign()'s
    read and its write left a seal over what it was no longer, and nothing
    signed it again. Every table sign() writes is sealed only as it was read:
    the recording binding stays unsigned and the next pass seals it as it
    became; the features, unchanged, are sealed by the first."""
    monkeypatch.setattr(p2p_identity, "_signing_key_cache", NODE)
    recording = str(uuid.uuid4())
    with conn.cursor() as cur:
        track = _track(cur)
        _record_row(cur, "features", track, _source(cur, track, FP, duration=240), _FEATURES)
        cur.execute("""INSERT INTO track_mbids (recording_mbid, track_id, confidence, matcher_version)
                       VALUES (%s, %s, 'name_exact', %s)""", (recording, track, rs.MATCHER_VERSION))
    real = sign_audio._collect_enrichment

    def then_change(*a, **kw):
        n = real(*a, **kw)                                  # read and signed
        _save(scratch_dsn, "UPDATE track_mbids SET confidence = 'positional' WHERE recording_mbid = %s",
              (recording,))
        return n

    monkeypatch.setattr(sign_audio, "_collect_enrichment", then_change)
    assert _sign(scratch_dsn) == 1                          # the features
    monkeypatch.setattr(sign_audio, "_collect_enrichment", real)

    def binding():
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""SELECT track_id::text AS entity, created_at AS fetched_at,
                                  recording_mbid::text AS recording_mbid,
                                  confidence::text AS confidence, matcher_version,
                                  author_pubkey, signature
                             FROM track_mbids WHERE recording_mbid = %s""", (recording,))
            return cur.fetchone()

    assert binding()["signature"] is None
    assert _sign(scratch_dsn) == 1
    r = binding()
    content = rs.blake2b_hex(rs.canonical_enrichment_blob("track_mbid", r))
    assert r["confidence"] == "positional" and rs.verify(rs.enrichment_payload(
        r["author_pubkey"], "track_mbid", r["entity"], "", content, r["fetched_at"]),
        r["signature"], r["author_pubkey"])


# -- CANON-SYNC-1: other material, off-grid grids, streams off length ---------

def _instruments_pending(session, track, reanalyze=False) -> bool:
    import analysis_pace
    return _pending(session, track, analysis_pace.INSTRUMENTS_PENDING_SQL, reanalyze)


def test_an_imported_record_of_another_length_leaves_the_owned_file_pending(conn, session):
    """Q6: a peer's analysis of another recording under this track (the
    master's of Elvis's 141 s "Stuck on You" under Lionel Richie's 194 s
    file) is no analysis of the file: the policy that leaves imported records
    alone covers only the file's own material."""
    with conn.cursor() as cur:
        track = _track(cur)
        foreign = _source(cur, track, OTHER, imported=True, duration=141)
        _embedding(cur, track, foreign)
        _features(cur, track, foreign)
        cur.execute("""INSERT INTO track_instruments (track_id, instruments, analysis_source_id,
                                                      analysis_version)
                       VALUES (%s, '{"piano": 1}', %s, 2)""", (track, foreign))
        _file(cur, track, "/music/a.flac", duration=194)
    assert _pending(session, track, EMBEDDINGS)
    assert _pending(session, track, FEATURES)
    assert _instruments_pending(session, track)


def test_an_imported_record_of_the_files_length_waits_for_its_print(conn, session, prints):
    """Before the file registers, a record of its length may be its material
    and the policy holds; once its print joins another group, the record is
    another material and the file is analysed."""
    with conn.cursor() as cur:
        track = _track(cur)
        foreign = _source(cur, track, OTHER, imported=True, duration=240)
        _embedding(cur, track, foreign)
        mf = _file(cur, track, "/music/a.flac", duration=240.4)
    assert not _pending(session, track, EMBEDDINGS)
    prints["/music/a.flac"] = FP
    _register(session, conn, track, mf)
    assert _pending(session, track, EMBEDDINGS)


def _cut_grid(cur, track, source, cut_from) -> tuple:
    """A grid cut from `cut_from` seconds of audio, linked to `source`:
    its embedding and how many segments it holds."""
    eid, idxs = _grid(cur, track, source, cut_from)
    return eid, len(idxs)


def test_an_off_grid_grid_is_never_sealed_nor_served(conn, scratch_dsn, monkeypatch):
    """§4: segments cut from a 230 s copy under a 183 s declaration — every
    gate refuses them, so the notary seals none and the sync serves none."""
    monkeypatch.setattr(p2p_identity, "_signing_key_cache", NODE)
    with conn.cursor() as cur:
        track = _track(cur)
        short = _source(cur, track, FP, duration=183,
                        media_file=_file(cur, track, "/music/a.flac", duration=183))
        eid, _ = _cut_grid(cur, track, short, 230)
    assert _sign(scratch_dsn) == 0
    with conn.cursor() as cur:
        _seal_own(cur, eid, track, FP, 183)
        cur.execute("INSERT INTO signing_batches (batch_root, author_pubkey, worker_date, worker_sig, authority) "
                    "VALUES (%s, %s, now(), %s, %s)", ("ab" * 32, pub(NODE), "0" * 128, "0" * 64))
        cur.execute("UPDATE embedding_segments SET batch_root = %s WHERE embedding_id = %s",
                    ("ab" * 32, eid))
    assert sync_queries.pull_segments(conn, [track])["items"] == []


def test_the_start_re_points_an_own_off_grid_grid_to_the_copy_it_fits(conn, scratch_dsn,
                                                                         monkeypatch):
    """off_grid_v1: the grid goes to the shortest first-hand file row its
    segments fit, its seals shed and signed again over that declaration; a
    grid no row of its track fits is deleted; an imported one is left."""
    import db_migrate
    monkeypatch.setattr(p2p_identity, "_signing_key_cache", NODE)
    with conn.cursor() as cur:
        track, lone, theirs = _track(cur), _track(cur), _track(cur)
        short = _source(cur, track, FP, duration=183,
                        media_file=_file(cur, track, "/music/a.flac", duration=183))
        fit = _source(cur, track, NEAR, duration=230,
                      media_file=_file(cur, track, "/music/b.flac", duration=230, source=False))
        _source(cur, track, OTHER, duration=300,
                media_file=_file(cur, track, "/music/c.flac", duration=300, source=False))
        moved, n = _cut_grid(cur, track, short, 230)
        _seal_own(cur, moved, track, FP, 183)
        gone, _ = _cut_grid(cur, lone, _source(cur, lone, FP, duration=60,
                                            media_file=_file(cur, lone, "/music/d.flac",
                                                             duration=60)), 230)
        kept, _ = _cut_grid(cur, theirs, _source(cur, theirs, FP, imported=True, duration=60), 230)
    c = psycopg2.connect(scratch_dsn)
    try:
        assert db_migrate._repair_off_grid(c) == {"repointed": 1, "segment_seals_shed": n,
                                                  "deleted": 1}
    finally:
        c.close()
    with conn.cursor() as cur:
        kept_source = cur_source(cur, kept)
        cur.execute("SELECT id, analysis_source_id FROM embeddings ORDER BY id")
        assert cur.fetchall() == sorted([(moved, fit), (kept, kept_source)])
        assert gone not in (moved, kept)
    assert _sign(scratch_dsn) == n
    with conn.cursor() as cur:
        assert _verifies(cur, moved, track, NEAR)


def cur_source(cur, eid):
    cur.execute("SELECT analysis_source_id FROM embeddings WHERE id = %s", (eid,))
    return cur.fetchone()[0]


def _slot(cur, track, length_ms):
    album = str(uuid.uuid4())
    cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'LP')", (album,))
    cur.execute("INSERT INTO album_tracks (album_id, track_id, disc, position, length_ms) "
                "VALUES (%s, %s, 1, 1, %s)", (album, track, length_ms))


def test_the_start_drops_own_stream_analysis_of_a_length_its_track_has_nowhere(
        conn, scratch_dsn):
    """stream_off_length_v1 (§3.1): a stream resolved to another recording
    before the length gate; one within the tolerance, one of a track listed
    at no length and an imported one stay."""
    import db_migrate
    with conn.cursor() as cur:
        off, near, unlisted, theirs = (_track(cur) for _ in range(4))
        for t in (off, near, theirs):
            _slot(cur, t, 194000)
            _slot(cur, t, 360000)
        _slot(cur, unlisted, None)
        for t, dur, imported in ((off, 141, False), (near, 200, False), (unlisted, 141, False),
                                 (theirs, 141, True)):
            src = _source(cur, t, OTHER, duration=dur, imported=imported,
                          provider=None if imported else "lossy-test", lossless=False)
            _embedding(cur, t, src)
            _features(cur, t, src)
    c = psycopg2.connect(scratch_dsn)
    try:
        counts = db_migrate._drop_streams_off_length(c)
    finally:
        c.close()
    assert counts == {"embeddings": 1, "audio_features": 1, "track_instruments": 0,
                      "analysis_sources": 1}
    with conn.cursor() as cur:
        cur.execute("SELECT track_id::text FROM embeddings")
        assert sorted(r[0] for r in cur.fetchall()) == sorted([near, unlisted, theirs])
