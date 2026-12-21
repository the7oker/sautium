"""embedding_seals (ANALYSED-SET-1, 2026-12-11): each bundle's seal counts,
kept by the triggers on embedding_segments, on a real PostgreSQL built from
the migrations — skipped without a cluster.

- After every writer of segments — a statement of each kind, an import, the
  notary's sign and stamp, a shed, a canon merge, a segment's and an
  embedding's delete, a TRUNCATE — the table equals a recount of
  embedding_segments (the oracle).
- Two writers over overlapping bundles wait for each other in embedding_id
  order, never deadlock.
- 108's backfill counts a node's bundles once, and again is a no-op.
- The readers that moved onto the counts answer, row for row, what their
  SQL before the move answered — the earlier SQL is kept here as the
  oracle, verbatim from dev main 97c3cbb8: HELD_EMBEDDING row by row (the
  rule the gap sets and the importers compose too; the announce tail and
  the holdings filter run whole), the carry's first-hand sealed set (its
  offer and offer_is_cut), the enriched artists, the holdings version and
  the notary's pending tracks. Since SYNC-SEAL-2 (2026-12-21, B-467) a grid
  is held and offered of the served model alone: the oracle's held rule and
  first-hand set take sync_queries.served_model too.
- A write with the triggers off is put right by embedding_seals_recount()."""

import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
for p in (REPO, REPO / "backend"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

psycopg2 = pytest.importorskip("psycopg2")
import psycopg2.extras  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import birth_authority  # noqa: E402
import database  # noqa: E402
import sign_audio  # noqa: E402
from canon.identity import _shed_track_seals, _update_track_uuid  # noqa: E402
from desktop import sync_client  # noqa: E402
from desktop.p2p import birth_cert, record_sig as rs, sync_queries, witness  # noqa: E402
from tests.p2p.sealed_records import pub, seal_track, vector  # noqa: E402
from tests.p2p.test_witness import AUTHORITY, ISSUER  # noqa: E402

MODEL = rs.SEGMENT_MODEL_UUID
OTHER = sync_client.model_uuid("other")
SIG, AUTHOR, ROOT = "s" * 128, "a" * 64, "b" * 64
KEY = Ed25519PrivateKey.generate()

RECOUNT = """
    SELECT embedding_id, count(*)::int,
           count(*) FILTER (WHERE signature IS NULL)::int,
           count(*) FILTER (WHERE signature IS NOT NULL AND batch_root IS NOT NULL)::int
      FROM embedding_segments GROUP BY embedding_id ORDER BY embedding_id"""

# -- the readers' SQL before the move (dev main 97c3cbb8), the oracle ----------

OLD_HELD_EMBEDDING = """((s.id IS NOT NULL AND NOT s.imported)
     OR (EXISTS (SELECT 1 FROM embedding_segments es WHERE es.embedding_id = e.id)
         AND (NOT EXISTS (SELECT 1 FROM embedding_segments es
                           WHERE es.embedding_id = e.id AND es.signature IS NULL)
              OR (s.id IS NULL
                  AND EXISTS (SELECT 1 FROM media_files f
                               WHERE f.track_id = e.track_id AND f.is_analysis_source)))))"""
OLD_FIRST_HAND_SEALED = """
    SELECT DISTINCT e.track_id
      FROM embeddings e
      JOIN analysis_sources s ON s.id = e.analysis_source_id
     WHERE NOT s.imported
       AND EXISTS (SELECT 1 FROM embedding_segments es
                    WHERE es.embedding_id = e.id
                      AND es.signature IS NOT NULL
                      AND es.batch_root IS NOT NULL)"""
OLD_ENRICHED = """SELECT DISTINCT ta.artist_id::text AS artist_uuid
           FROM track_artists ta
           WHERE EXISTS (SELECT 1 FROM embeddings e WHERE e.track_id = ta.track_id)
              OR EXISTS (SELECT 1 FROM audio_features af WHERE af.track_id = ta.track_id)"""
# held and offered since SYNC-SEAL-2 (2026-12-21, B-467): the served model's grid alone
OLD_HELD_SERVED = f"({sync_queries.served_model('e')} AND {OLD_HELD_EMBEDDING})"
OLD_FIRST_HAND_SERVED = OLD_FIRST_HAND_SEALED + f"\n       AND {sync_queries.served_model('e')}"
OLD_UNSEALED = "(SELECT count(*) FROM embedding_segments WHERE signature IS NULL)"
OLD_PENDING = f"""
        SELECT DISTINCT e.track_id::text AS tid
          FROM embedding_segments s
          JOIN embeddings e         ON e.id = s.embedding_id
          JOIN analysis_sources src ON src.id = e.analysis_source_id
         WHERE s.signature IS NULL AND (NOT src.imported) AND NOT {sync_queries.off_grid_sql("e", "src")}
        UNION
        SELECT a.track_id::text
          FROM audio_features a
          JOIN analysis_sources src ON src.id = a.analysis_source_id
         WHERE a.signature IS NULL AND (NOT src.imported)
        UNION
        SELECT i.track_id::text
          FROM track_instruments i
          JOIN analysis_sources src ON src.id = i.analysis_source_id
         WHERE i.signature IS NULL AND (NOT src.imported)"""


@pytest.fixture(autouse=True)
def trusted(monkeypatch):
    for mirror in (birth_cert, witness, sync_client, birth_authority):
        monkeypatch.setattr(mirror, "TRUSTED_AUTHORITIES", [ISSUER])


@pytest.fixture
def conn(scratch_dsn):
    c = psycopg2.connect(scratch_dsn)
    c.autocommit = True
    with c.cursor() as cur:
        cur.execute("TRUNCATE tracks, albums, artists, embedding_models, signing_batches, "
                    "seed_picks CASCADE")
        cur.execute("INSERT INTO embedding_models (id, name, dimension) "
                    "VALUES (%s, %s, 512), (%s, 'other', 512)", (MODEL, rs.SEGMENT_MODEL_NAME, OTHER))
        cur.execute("""INSERT INTO signing_batches (batch_root, author_pubkey, worker_date,
                                                    worker_sig, authority)
                       VALUES (%s, %s, now(), 'w', %s)""", (ROOT, AUTHOR, ISSUER))
    yield c
    c.close()


def _vec(seed: int) -> str:
    return "[" + ",".join(repr(v) for v in vector(seed)) + "]"


def _track(cur, title="t") -> str:
    tid = str(uuid.uuid4())
    cur.execute("INSERT INTO tracks (id, title) VALUES (%s, %s)", (tid, title))
    return tid


def _source(cur, track, *, imported=False, duration=240) -> int:
    cur.execute("""INSERT INTO analysis_sources (track_id, chromaprint, duration_seconds,
                                                 grid_version, imported)
                   VALUES (%s, 'AQAA', %s, %s, %s) RETURNING id""",
                (track, duration, rs.GRID_VERSION, imported))
    return cur.fetchone()[0]


def _bundle(cur, track, source, states: str, *, model=MODEL, first=0) -> int:
    """An embedding of `track` under `source` (None: no source row) and one
    segment per state: u unsigned, g signed awaiting its stamp, s sealed
    and stamped."""
    cur.execute("""INSERT INTO embeddings (track_id, model_id, vector, analysis_source_id,
                                           analysis_version)
                   VALUES (%s, %s, %s::vector, %s, 2) RETURNING id""",
                (track, model, _vec(1), source))
    emb = cur.fetchone()[0]
    _segments(cur, emb, states, first)
    return emb


def _segments(cur, emb, states: str, first=0) -> None:
    for i, state in enumerate(states):
        seal = {"u": (None, None, None), "g": (AUTHOR, SIG, None), "s": (AUTHOR, SIG, ROOT)}[state]
        cur.execute("""INSERT INTO embedding_segments (embedding_id, segment_index, vector,
                                                       author_pubkey, signature, batch_root)
                       VALUES (%s, %s, %s::vector, %s, %s, %s)""",
                    (emb, first + i, _vec(i + 2), *seal))


def _exact(conn) -> None:
    """The table is the recount: every bundle holding segments, its three
    counts; a row whose segments all went stays at zero, of an embedding
    still there, and nothing else."""
    with conn.cursor() as cur:
        cur.execute("""SELECT embedding_id, segments, unsigned, stamped FROM embedding_seals
                        WHERE segments > 0 ORDER BY embedding_id""")
        kept = cur.fetchall()
        cur.execute(RECOUNT)
        assert kept == cur.fetchall()
        cur.execute("""SELECT count(*) FROM embedding_seals z
                        WHERE z.segments = 0 AND (z.unsigned <> 0 OR z.stamped <> 0
                              OR NOT EXISTS (SELECT 1 FROM embeddings e WHERE e.id = z.embedding_id))""")
        assert cur.fetchone() == (0,)


def _counts(conn, emb):
    with conn.cursor() as cur:
        cur.execute("SELECT segments, unsigned, stamped FROM embedding_seals WHERE embedding_id = %s",
                    (emb,))
        return cur.fetchone()


# -- every writer keeps the counts --------------------------------------------

def test_each_kind_of_statement_moves_its_bundles_counts(conn):
    with conn.cursor() as cur:
        a, b = _track(cur), _track(cur)
        ea = _bundle(cur, a, _source(cur, a), "uuuu")
        eb = _bundle(cur, b, _source(cur, b, imported=True), "ss")
        _exact(conn)
        assert _counts(conn, ea) == (4, 4, 0)
        # the notary's two stages, over both bundles in one statement each
        cur.execute("UPDATE embedding_segments SET author_pubkey = %s, signature = %s "
                    "WHERE signature IS NULL AND segment_index < 3", (AUTHOR, SIG))
        assert _counts(conn, ea) == (4, 1, 0)
        cur.execute("UPDATE embedding_segments SET batch_root = %s WHERE embedding_id = %s "
                    "AND signature IS NOT NULL AND segment_index < 2", (ROOT, ea))
        assert _counts(conn, ea) == (4, 1, 2)
        # a change the seal guard sheds, and one that moves no count
        cur.execute("UPDATE embedding_segments SET vector = %s::vector "
                    "WHERE embedding_id = %s AND segment_index = 0", (_vec(9), eb))
        cur.execute("UPDATE embedding_segments SET merkle_proof = '[]' WHERE embedding_id = %s", (ea,))
        assert _counts(conn, eb) == (2, 1, 1)
        _exact(conn)
        cur.execute("DELETE FROM embedding_segments WHERE embedding_id = %s AND segment_index = 3",
                    (ea,))
        assert _counts(conn, ea) == (3, 0, 2)
        cur.execute("DELETE FROM embedding_segments WHERE embedding_id = %s", (eb,))
        assert _counts(conn, eb) == (0, 0, 0)                  # stays at zero until its embedding goes
        _exact(conn)
        # what no writer of ours does, and the counts follow anyway
        cur.execute("UPDATE embedding_segments SET embedding_id = %s WHERE embedding_id = %s "
                    "AND segment_index = 2", (eb, ea))
        assert (_counts(conn, ea), _counts(conn, eb)) == ((2, 0, 2), (1, 0, 0))
        cur.execute("""INSERT INTO embedding_segments (embedding_id, segment_index, vector)
                       VALUES (%s, 0, %s::vector), (%s, 5, %s::vector)
                       ON CONFLICT (embedding_id, segment_index) DO UPDATE
                       SET signature = NULL, author_pubkey = NULL, batch_root = NULL""",
                    (ea, _vec(3), ea, _vec(4)))
        assert _counts(conn, ea) == (3, 2, 1)
        _exact(conn)
        cur.execute("DELETE FROM embeddings WHERE id = %s", (eb,))   # the cascade
        assert _counts(conn, eb) is None
        cur.execute("DELETE FROM tracks WHERE id = %s", (a,))       # the cascade, two levels down
        assert _counts(conn, ea) is None
        _exact(conn)


def test_a_truncate_leaves_no_counts(conn):
    with conn.cursor() as cur:
        t = _track(cur)
        _bundle(cur, t, _source(cur, t), "su")
        cur.execute("TRUNCATE embedding_segments")
        cur.execute("SELECT count(*) FROM embedding_seals")
        assert cur.fetchone() == (0,)
        _bundle(cur, t, None, "s", model=OTHER)
        _exact(conn)


def test_a_drifted_count_is_loud(conn):
    """A delete of segments the table never counted can only be drift: the
    writer's statement is refused, naming the recount that repairs it."""
    with conn.cursor() as cur:
        t = _track(cur)
        emb = _bundle(cur, t, _source(cur, t), "uu")
        cur.execute("DELETE FROM embedding_seals WHERE embedding_id = %s", (emb,))
        with pytest.raises(psycopg2.errors.CheckViolation) as refused:
            cur.execute("DELETE FROM embedding_segments WHERE embedding_id = %s", (emb,))
    assert "embedding_seals_recount()" in refused.value.diag.message_hint


def test_the_recount_repairs_a_write_made_with_the_triggers_off(conn):
    """A hand backfill that turns the triggers off for speed moves no count
    (an undercount no CHECK sees); the one recount puts them right."""
    with conn.cursor() as cur:
        t = _track(cur)
        emb = _bundle(cur, t, _source(cur, t), "ss")
        cur.execute("ALTER TABLE embedding_segments DISABLE TRIGGER USER")
        try:
            cur.execute("UPDATE embedding_segments SET signature = NULL, author_pubkey = NULL, "
                        "batch_root = NULL WHERE embedding_id = %s", (emb,))
        finally:
            cur.execute("ALTER TABLE embedding_segments ENABLE TRIGGER USER")
        assert _counts(conn, emb) == (2, 0, 2)                  # drifted, silently
        cur.execute("SELECT embedding_seals_recount()")
    assert _counts(conn, emb) == (2, 2, 0)
    _exact(conn)
    conn.autocommit = False                      # a snapshot older than its lock: refused
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            with pytest.raises(psycopg2.errors.RaiseException):
                cur.execute("SELECT embedding_seals_recount()")
    finally:
        conn.rollback()
        conn.autocommit = True


def test_an_import_counts_the_bundle_it_writes_and_the_one_it_replaces(conn, scratch_dsn):
    author = Ed25519PrivateKey.generate()
    with conn.cursor() as cur:
        track = _track(cur)
        seal_track(cur, author, track, MODEL, recording=str(uuid.uuid4()), segments=4)
    payload = sync_queries.PULL_HANDLERS["segments"](conn, [track])
    with conn.cursor() as cur:
        for table in ("embeddings", "audio_features", "track_mbids", "analysis_sources"):
            cur.execute(f"DELETE FROM {table} WHERE track_id = %s", (track,))
        _bundle(cur, track, _source(cur, track, imported=True), "u")   # an unsealed grid, replaced
    client = sync_client.SyncClient(None, scratch_dsn)                   # a share file's import
    try:
        assert client._import_items("segments", payload) == 1
    finally:
        client._close_conn()
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM embeddings WHERE track_id = %s", (track,))
        (emb,) = cur.fetchone()
    assert _counts(conn, emb) == (4, 0, 4)
    _exact(conn)


def test_the_notarys_sign_and_stamp_move_their_bundles_counts(conn, scratch_dsn, monkeypatch):
    monkeypatch.setattr(sign_audio, "load_signing_key", lambda _s: KEY)

    def stamp(root, key, author):
        date, ip_hash = "2026-12-11T10:00:00Z", str(uuid.uuid4())
        return {"root": root, "date": date, "ip_hash": ip_hash, "authority": ISSUER, "v": 2,
                "sig": AUTHORITY.sign(rs.timestamp_payload(root, date, ip_hash)).hex(),
                "not_before": None}
    monkeypatch.setattr(sign_audio, "_timestamp_root", stamp)
    with conn.cursor() as cur:
        tracks = [_track(cur) for _ in range(3)]
        bundles = [_bundle(cur, t, _source(cur, t), "uuu") for t in tracks]
        off = _bundle(cur, tracks[0], _source(cur, tracks[0], duration=20), "uuuuu", model=OTHER)
    notary = psycopg2.connect(scratch_dsn, cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        assert sign_audio.sign(notary).signed == 9
        assert [_counts(conn, e) for e in bundles] == [(3, 0, 0)] * 3
        assert _counts(conn, off) == (5, 5, 0)                 # off its grid: never sealed
        _exact(conn)
        assert sign_audio.stamp(notary).stamped == 9
    finally:
        notary.close()
    assert [_counts(conn, e) for e in bundles] == [(3, 0, 3)] * 3
    _exact(conn)


def _session(scratch_dsn):
    engine = database.make_engine(scratch_dsn)
    return engine, sessionmaker(bind=engine)()


def test_a_shed_and_a_merge_move_the_counts_and_the_readers_follow_the_track(conn, scratch_dsn):
    """A shed unseals a track's segments (a statement the trigger counts);
    a merge re-points the old track's better analysis at the target and
    sheds it, its target's own grid deleted — the counts are the bundle's,
    so the re-point moves none of them, and every reader reads the track
    off the embedding as it now is (B-385: the merge stamps no track)."""
    with conn.cursor() as cur:
        shed, old, new = _track(cur), _track(cur), _track(cur)
        e_shed = _bundle(cur, shed, _source(cur, shed), "ss")
        e_old = _bundle(cur, old, _source(cur, old), "sss")
        e_new = _bundle(cur, new, _source(cur, new, imported=True), "ss")
    engine, db = _session(scratch_dsn)
    try:
        _shed_track_seals(db, shed)
        db.commit()
        assert _counts(conn, e_shed) == (2, 2, 0)
        _exact(conn)
        assert _first_hand(conn) == _first_hand(conn, OLD_FIRST_HAND_SEALED) == {old}
        assert _update_track_uuid(db, old, new) == new
        db.commit()
    finally:
        db.close()
        engine.dispose()
    assert _counts(conn, e_old) == (3, 3, 0)
    assert _counts(conn, e_new) is None
    _exact(conn)
    with conn.cursor() as cur:
        cur.execute("SELECT track_id::text FROM embeddings WHERE id = %s", (e_old,))
        assert cur.fetchone() == (new,)
    _same_readers(conn)


def test_two_writers_over_the_same_bundles_wait_and_never_deadlock(conn, scratch_dsn):
    """The first writer has moved bundle B and stays open. The second's one
    statement moves A and B: making its rows, it waits at B for the first
    and holds no row of the table, so the first can still move A in a
    statement of its own and commit — then the second goes on. A trigger
    that locked as it updated would hold A there while waiting for B, and
    the first's move of A would close the cycle: a deadlock."""
    with conn.cursor() as cur:
        ta, tb = _track(cur), _track(cur)
        ea = _bundle(cur, ta, _source(cur, ta), "uu")
        eb = _bundle(cur, tb, _source(cur, tb), "uu")
    first = psycopg2.connect(scratch_dsn)
    second = psycopg2.connect(scratch_dsn)
    sign = ("UPDATE embedding_segments SET author_pubkey = %s, signature = %s "
            "WHERE embedding_id = ANY(%s) AND segment_index = %s")
    try:
        with first.cursor() as c1:
            c1.execute("SET lock_timeout = '10s'")
            c1.execute(sign, (AUTHOR, SIG, [eb], 0))
        failed = []

        def go():
            try:
                with second.cursor() as c2:
                    c2.execute("SET lock_timeout = '10s'")
                    c2.execute(sign, (AUTHOR, SIG, [ea, eb], 1))
                second.commit()
            except psycopg2.Error as e:          # what the test reports, never swallowed
                failed.append(e)
        worker = threading.Thread(target=go)
        worker.start()
        _waiting_for_a_lock(conn, second)
        with conn.cursor() as free:              # A is nobody's while the second waits
            free.execute("SELECT 1 FROM embedding_seals WHERE embedding_id = %s "
                         "FOR NO KEY UPDATE NOWAIT", (ea,))
        with first.cursor() as c1:
            c1.execute(sign, (AUTHOR, SIG, [ea], 0))
        first.commit()
        worker.join(30)
        assert not worker.is_alive() and failed == []
    finally:
        first.close()
        second.close()
    assert _counts(conn, ea) == _counts(conn, eb) == (2, 0, 0)
    _exact(conn)


def test_a_bundle_emptied_between_the_insert_and_the_lock_keeps_its_row(conn, scratch_dsn):
    """A statement adding a segment to a bundle sees its row at the insert;
    another's delete of the bundle's last segment commits before the first
    locks it. The row stays, at zero, and the first's count lands on it —
    a row taken there would lose it."""
    with conn.cursor() as cur:
        t = _track(cur)
        emb = _bundle(cur, t, _source(cur, t), "u")
        # the window, held open by an advisory lock the test owns
        cur.execute("""CREATE FUNCTION seals_test_pause() RETURNS trigger AS $$
                       BEGIN
                           IF current_setting('as1.pause', true) = 'on' THEN
                               PERFORM pg_advisory_lock_shared(4389);
                               PERFORM pg_advisory_unlock_shared(4389);
                           END IF;
                           RETURN NULL;
                       END $$ LANGUAGE plpgsql""")
        cur.execute("CREATE TRIGGER pause AFTER INSERT ON embedding_seals "
                    "FOR EACH STATEMENT EXECUTE FUNCTION seals_test_pause()")
    adder = psycopg2.connect(scratch_dsn)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock(4389)")
        failed = []

        def go():
            try:
                with adder.cursor() as c:
                    c.execute("SET as1.pause = 'on'")
                    c.execute("INSERT INTO embedding_segments (embedding_id, segment_index, vector) "
                              "VALUES (%s, 1, %s::vector)", (emb, _vec(5)))
                    c.execute("SET as1.pause = 'off'")
                adder.commit()
            except psycopg2.Error as e:          # what the test reports, never swallowed
                failed.append(e)
        worker = threading.Thread(target=go)
        worker.start()
        _waiting_for_a_lock(conn, adder)
        with conn.cursor() as cur:               # the last segment goes, and its row
            cur.execute("DELETE FROM embedding_segments WHERE embedding_id = %s AND segment_index = 0",
                        (emb,))
        assert _counts(conn, emb) == (0, 0, 0)
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(4389)")
        worker.join(30)
        assert not worker.is_alive() and failed == []
    finally:
        adder.close()
        with conn.cursor() as cur:
            cur.execute("DROP TRIGGER pause ON embedding_seals")
            cur.execute("DROP FUNCTION seals_test_pause()")
    assert _counts(conn, emb) == (1, 1, 0)
    _exact(conn)


def _waiting_for_a_lock(conn, other) -> None:
    """Until `other`'s backend stands at a lock, read from pg_stat_activity
    (a bounded wait on the database's own state, as test_zero_shot_db's)."""
    pid, deadline = other.get_backend_pid(), time.monotonic() + 20
    with conn.cursor() as cur:
        while time.monotonic() < deadline:
            cur.execute("SELECT 1 FROM pg_stat_activity WHERE pid = %s AND wait_event_type = 'Lock'",
                        (pid,))
            if cur.fetchone():
                return
            time.sleep(0.05)
    pytest.fail("the second writer never waited")


# -- 108's backfill ------------------------------------------------------------

def test_the_delta_counts_a_nodes_bundles_once(conn):
    with conn.cursor() as cur:
        t, u = _track(cur), _track(cur)
        _bundle(cur, t, _source(cur, t), "sgu")
        _bundle(cur, u, _source(cur, u, imported=True), "ss")
        _bundle(cur, u, None, "u", model=OTHER)
        # a node from before 108: no table, no trigger
        cur.execute("DROP TABLE embedding_seals CASCADE")
        cur.execute("DROP FUNCTION embedding_seals_shift() CASCADE")
        delta = (REPO / "desktop" / "migrations" / "108_embedding_seals.sql").read_text()
        cur.execute(delta)
        _exact(conn)
        cur.execute(delta)                                      # again: a no-op
        _exact(conn)
        _bundle(cur, t, None, "s", model=OTHER)                 # and the triggers count
        _exact(conn)


# -- the readers answer as before ---------------------------------------------

def _rows(conn, sql, params=None):
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def _first_hand(conn, sql=None) -> set:
    return {r[0] for r in _rows(conn, f"SELECT track_id::text FROM ({sql or sync_queries._FIRST_HAND_SEALED}) m")}


def _held(conn, rule) -> list:
    return _rows(conn, f"""SELECT e.id, {rule} FROM embeddings e
                             LEFT JOIN analysis_sources s ON s.id = e.analysis_source_id
                            ORDER BY e.id""")


def _same_readers(conn, monkeypatch=None) -> None:
    """Every reader's answer under the counts against its SQL before them."""
    assert _held(conn, sync_queries.HELD_EMBEDDING) == _held(conn, OLD_HELD_SERVED)
    assert _first_hand(conn) == _first_hand(conn, OLD_FIRST_HAND_SERVED)
    assert (sorted(sync_queries.get_enriched_artist_uuids(conn))
            == sorted(r[0] for r in _rows(conn, OLD_ENRICHED)))
    version = sync_queries.holdings_version(conn)
    with conn.cursor() as cur:
        cur.execute(f"SELECT {OLD_UNSEALED}")
        assert version.split(".")[2] == str(cur.fetchone()[0])
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        assert sorted(sign_audio._pending_tracks(cur, False)) == sorted(r[0] for r in _rows(conn, OLD_PENDING))
    old_sets = {
        "_FIRST_HAND_SEALED": OLD_FIRST_HAND_SERVED,
        "ANNOUNCE_TAIL_SQL": sync_queries.ANNOUNCE_TAIL_SQL.replace(
            sync_queries.HELD_EMBEDDING, OLD_HELD_SERVED),
        "_HOLDINGS_TRACKS_SQL": sync_queries._HOLDINGS_TRACKS_SQL.replace(
            sync_queries.HELD_EMBEDDING, OLD_HELD_SERVED),
    }
    for name, old in old_sets.items():
        assert old != getattr(sync_queries, name), name           # the oracle is the earlier SQL
    new = _answers(conn)
    mp = pytest.MonkeyPatch()
    try:
        for name, old in old_sets.items():
            mp.setattr(sync_queries, name, old)
        assert new == _answers(conn)
    finally:
        mp.undo()


def _answers(conn) -> dict:
    with conn.cursor() as cur:
        cur.execute(sync_queries._HOLDINGS_TRACKS_SQL)
        holdings = sorted(r[0] for r in cur.fetchall())
    return {"carry": sync_queries.get_pushable_tracks(conn, 500),
            "cut": sync_queries.offer_is_cut(conn),
            "announce": sync_queries.get_announce_tail_uuids(conn, 500),
            "holdings": holdings}


@pytest.fixture
def library(conn):
    """A node holding every state the rules tell apart, artists and
    tracklists around them; returns the conn."""
    with conn.cursor() as cur:
        album, seed_album = str(uuid.uuid4()), str(uuid.uuid4())
        cur.execute("INSERT INTO albums (id, title, musicbrainz_id) VALUES (%s, 'LP', %s), (%s, 'Seed', NULL)",
                    (album, str(uuid.uuid4()), seed_album))
        cur.execute("INSERT INTO seed_picks (album_id, tier, rank) VALUES (%s, 1, 1)", (seed_album,))
        cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, '/m') RETURNING id",
                    (album,))
        variant = cur.fetchone()[0]
        artists = []
        for n in range(8):
            a = str(uuid.uuid4())
            cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (a, f"artist {n}"))
            if n % 2:
                cur.execute("INSERT INTO artist_bios (artist_id, source, listeners) VALUES (%s, 'lastfm', %s)",
                            (a, n * 1000))
            if n % 3 == 0:
                cur.execute("INSERT INTO artist_mbids (mbid, artist_id, confidence) VALUES (%s, %s, %s)",
                            (str(uuid.uuid4()), a, "phantom" if n == 6 else "name_exact"))
            artists.append(a)
        position = 0

        def track(n, slot=True, seed=False, artist=None):
            nonlocal position
            t = _track(cur, f"t{n}")
            cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'primary')",
                        (t, artist or artists[n % len(artists)]))
            if n % 4 == 1:
                cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'featured')",
                            (t, artists[(n + 3) % len(artists)]))
            if slot:
                position += 1
                cur.execute("""INSERT INTO album_tracks (album_id, track_id, position, recording_mbid)
                               VALUES (%s, %s, %s, %s)""",
                            (seed_album if seed else album, t, position, str(uuid.uuid4())))
            return t

        def features(t, source, signed, stamped):
            cur.execute("""INSERT INTO audio_features (track_id, bpm, analysis_source_id, analysis_version,
                                                       author_pubkey, signature, batch_root)
                           VALUES (%s, 120, %s, 2, %s, %s, %s)""",
                        (t, source, *((AUTHOR, SIG) if signed else (None, None)), ROOT if stamped else None))

        def instruments(t, source, signed):
            cur.execute("""INSERT INTO track_instruments (track_id, instruments, analysis_source_id,
                                                          analysis_version, author_pubkey, signature,
                                                          batch_root)
                           VALUES (%s, '{"piano": 0.5}', %s, 2, %s, %s, %s)""",
                        (t, source, *((AUTHOR, SIG, ROOT) if signed else (None, None, None))))

        n = 0
        for states in ("sss", "ssg", "ggg", "suu", "uuu", ""):          # first-hand, every seal state
            for seed in (False, True):
                n += 1
                t = track(n, seed=seed)
                src = _source(cur, t)
                _bundle(cur, t, src, states)
                features(t, src, signed=states == "sss", stamped=states == "sss")
                instruments(t, src, signed=states.startswith("s"))
        for states in ("ss", "sg", "su", "uu", ""):                     # imported
            n += 1
            t = track(n)
            src = _source(cur, t, imported=True)
            _bundle(cur, t, src, states)
            features(t, src, signed=bool(states), stamped=states == "ss")
        for file in (True, False):                                      # a legacy grid, no source
            n += 1
            t = track(n)
            _bundle(cur, t, None, "uu")
            if file:
                cur.execute("""INSERT INTO media_files (track_id, album_variant_id, file_path,
                                                        is_analysis_source)
                               VALUES (%s, %s, %s, true)""", (t, variant, f"/m/{n}.flac"))
        n += 1
        t = track(n)                                                    # off its declaration's grid
        _bundle(cur, t, _source(cur, t, duration=20), "uuuuu")
        n += 1
        t = track(n)        # two models: an imported grid half sealed, its own of another model
        _bundle(cur, t, _source(cur, t, imported=True), "su")
        _bundle(cur, t, _source(cur, t), "ss", model=OTHER)
        n += 1
        t = track(n, slot=False)                                        # a binding instead of a slot
        _bundle(cur, t, _source(cur, t), "ss")
        cur.execute("""INSERT INTO track_mbids (recording_mbid, track_id, confidence, author_pubkey,
                                                signature, batch_root)
                       VALUES (%s, %s, 'name_exact', %s, %s, %s)""", (str(uuid.uuid4()), t, AUTHOR, SIG, ROOT))
        for _ in range(3):                                              # features alone, own and unsigned
            n += 1
            alone = str(uuid.uuid4())                                   # an artist known by them alone
            cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (alone, f"alone {n}"))
            t = track(n, artist=alone)
            features(t, _source(cur, t), signed=False, stamped=False)
        for _ in range(20):                                             # phantom tracks, nothing analysed
            n += 1
            track(n)
    return conn


def test_the_readers_answer_row_for_row_as_before(library):
    answers = _answers(library)
    assert answers["carry"] and answers["announce"] and answers["holdings"]   # the fixture reaches them
    _same_readers(library)


def test_the_readers_answer_as_before_after_the_writers(library):
    with library.cursor() as cur:
        cur.execute("UPDATE embedding_segments SET author_pubkey = %s, signature = %s, batch_root = %s "
                    "WHERE signature IS NULL AND segment_index = 0", (AUTHOR, SIG, ROOT))
        cur.execute("UPDATE embedding_segments SET signature = NULL, author_pubkey = NULL, batch_root = NULL "
                    "WHERE segment_index = 2")
        cur.execute("DELETE FROM embedding_segments WHERE segment_index = 1")
        cur.execute("UPDATE media_files SET is_analysis_source = false")
    _exact(library)
    _same_readers(library)
