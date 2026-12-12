"""The sync walk's gap set and its rare search (desktop/p2p/sync_queries.
gap_tracks_sql, RARE_SEARCH_SQL; sync_walk.open_gaps), on a real PostgreSQL
built from the migrations — skipped without a cluster:

- the one statement partitions exactly as the reads it replaced did — the
  artists with a gap, sent back as a literal to be split by engagement and
  sent back again for their tracks (QUERY-AUDIT-1 § 3.1) — track for track,
  with the phantom layer on and off; a track two artists put in both halves
  is the core's once;
- the rare search names the artists the search from track_artists named;
- no statement the walk sends carries the artist set or the gap set: the
  text stays the size of the SQL however many artists have a gap;
- the run's set stays in PostgreSQL (a cursor held past its transaction),
  read from its start by each peer a batch at a time, no transaction left
  open between the reads, and its connection given back."""

import asyncio
import re
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import psycopg2
import psycopg2.extras
import pytest

REPO = Path(__file__).resolve().parents[2]
for p in (REPO, REPO / "backend"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

from desktop import sync_client  # noqa: E402
from desktop.p2p import sync_queries, sync_walk  # noqa: E402
from tests.p2p.sealed_records import seal_track  # noqa: E402

MODEL = sync_client.model_uuid("clap")
AUTHOR = Ed25519PrivateKey.generate()

# The reads the one statement replaced, as they were on dev main c2e2b26a:
# get_incomplete_artist_uuids, split_engaged, tracks_for_artists (twice).
_OLD_INCOMPLETE = f"""SELECT DISTINCT ta.artist_id::text AS artist_uuid
           FROM track_artists ta
           WHERE NOT {sync_queries._ANALYSED} OR NOT {sync_queries._FEATURED}
                 OR NOT {sync_queries._INSTRUMENTED}"""
_OLD_SPLIT = """
        SELECT DISTINCT ta.artist_id::text AS artist_uuid
          FROM track_artists ta
         WHERE ta.artist_id = ANY(%s::uuid[])
           AND (EXISTS (SELECT 1 FROM owned_files f
                         WHERE f.track_id = ta.track_id)
                OR EXISTS (SELECT 1 FROM listening_history lh
                            WHERE lh.track_id = ta.track_id
                              AND lh.completed AND NOT lh.skipped))"""
_OLD_TRACKS = """SELECT DISTINCT ta.track_id::text FROM track_artists ta
                    WHERE ta.artist_id = ANY(%s::uuid[])
                      AND (NOT %s
                           OR EXISTS (SELECT 1 FROM owned_files f WHERE f.track_id = ta.track_id)
                           OR EXISTS (SELECT 1 FROM listening_history lh
                                       WHERE lh.track_id = ta.track_id
                                         AND lh.completed AND NOT lh.skipped))"""
_OLD_RARE = f"""
    WITH engaged AS (
        SELECT DISTINCT ta.artist_id
          FROM track_artists ta
         WHERE EXISTS (SELECT 1 FROM owned_files f
                        WHERE f.track_id = ta.track_id)
            OR EXISTS (SELECT 1 FROM listening_history lh
                        WHERE lh.track_id = ta.track_id
                          AND lh.completed AND NOT lh.skipped)
    )
    SELECT ta.artist_id::text AS artist_uuid
      FROM engaged e
      JOIN track_artists ta ON ta.artist_id = e.artist_id
      LEFT JOIN artist_bios ab ON ab.artist_id = ta.artist_id
     WHERE NOT {sync_queries._ANALYSED}
       AND NOT {sync_queries._FEATURED}
     GROUP BY ta.artist_id
     ORDER BY MAX(ab.listeners) ASC NULLS FIRST, ta.artist_id
"""


def _old_core_and_bulk(conn, phantoms: bool) -> tuple[set, set]:
    with conn.cursor() as cur:
        cur.execute(_OLD_INCOMPLETE)
        incomplete = [r[0] for r in cur.fetchall()]
        cur.execute(_OLD_SPLIT, [incomplete])
        engaged = {r[0] for r in cur.fetchall()}
        rest = [a for a in incomplete if a not in engaged]
        cur.execute(_OLD_TRACKS, [sorted(engaged), not phantoms])
        core = {r[0] for r in cur.fetchall()}
        bulk = set()
        if phantoms and rest:
            cur.execute(_OLD_TRACKS, [rest, False])
            bulk = {r[0] for r in cur.fetchall()}
    return core, bulk


def _new(conn, phantoms: bool) -> dict:
    rows = sync_queries.db_query(conn, sync_queries.gap_tracks_sql(phantoms))
    return {r["track"]: r["core"] for r in rows}


@pytest.fixture
def conn(scratch_dsn):
    c = psycopg2.connect(scratch_dsn)
    c.autocommit = True
    with c.cursor() as cur:
        cur.execute("TRUNCATE tracks, albums, artists, embedding_models, listening_history CASCADE")
        cur.execute("DELETE FROM user_settings WHERE key = 'discovery.phantom_layer'")
        cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, 'clap', 512)",
                    (MODEL,))
    yield c
    c.close()


class _Library:
    def __init__(self, cur):
        self.cur = cur
        cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'LP') RETURNING id", (str(uuid.uuid4()),))
        album = cur.fetchone()[0]
        cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, '/m') RETURNING id",
                    (album,))
        self.variant = cur.fetchone()[0]

    def artist(self, name) -> str:
        aid = str(uuid.uuid4())
        self.cur.execute("INSERT INTO artists (id, name) VALUES (%s, %s)", (aid, name))
        return aid

    def track(self, *artists, owned=False, listened=None, done=False, held_by_hqp=False) -> str:
        """A track of `artists`: an owned file, a listen (completed, or
        skipped when "skipped"), all its analysis held (sealed by an
        author), a copy at the HQPlayer."""
        tid = str(uuid.uuid4())
        cur = self.cur
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 't')", (tid,))
        for n, a in enumerate(artists):
            cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, %s)",
                        (tid, a, "primary" if n == 0 else "featured"))
        if owned:
            cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path) VALUES (%s, %s, %s)",
                        (tid, self.variant, f"/m/{tid}.flac"))
        if held_by_hqp:
            cur.execute("""INSERT INTO hqp_library_files (track_id, album_variant_id, hqp_path)
                           VALUES (%s, %s, %s)""", (tid, self.variant, f"/hqp/{tid}.flac"))
        if listened:
            cur.execute("""INSERT INTO listening_history (track_id, started_at, completed, skipped)
                           VALUES (%s, now(), true, %s)""", (tid, listened == "skipped"))
        if done:
            seal_track(cur, AUTHOR, tid, MODEL, recording=str(uuid.uuid4()),
                       instruments={"piano": 0.5})
        return tid


def _seed(conn) -> dict:
    """Every way a track enters, or stays out of, the old partition."""
    with conn.cursor() as cur:
        lib = _Library(cur)
        owner, listener, skipper, hqp = (lib.artist(n) for n in ("Owner", "Listener", "Skipper", "Hqp"))
        stranger, complete, guest = (lib.artist(n) for n in ("Stranger", "Complete", "Guest"))
        t = {
            "owned_done": lib.track(owner, owned=True, done=True),     # a sibling: held, rides with its artist
            "owned_gap": lib.track(owner, owned=True),
            "owner_phantom": lib.track(owner),                          # engaged by its artist only
            "listened_gap": lib.track(listener, listened=True),
            "listener_phantom": lib.track(listener),
            "skipped_gap": lib.track(skipper, listened="skipped"),      # a skip engages nobody
            "hqp_gap": lib.track(hqp, held_by_hqp=True),
            "stranger_gap": lib.track(stranger),
            "stranger_done": lib.track(stranger, done=True),
            "complete_done": lib.track(complete, done=True),            # an artist with no gap: out
            "both": lib.track(owner, stranger),                         # core and bulk once: core
            "complete_and_stranger": lib.track(complete, stranger, done=True),
            "guest_owned_done": lib.track(guest, complete, owned=True, done=True),
            "no_artist": lib.track(),
            "owned_no_artist": lib.track(owned=True),                   # engaged, but no artist to ride with
            # a complete engaged artist's row drops before the split: bulk, by the stranger
            "guest_and_stranger_done": lib.track(guest, stranger, done=True),
        }
        # a partial state: segments and features held, no instruments
        partial = lib.track(stranger)
        seal_track(cur, AUTHOR, partial, MODEL, recording=str(uuid.uuid4()))
        t["partial"] = partial
        # an artist whose ONE gap is a missing kind: each kind keeps him out of the complete
        no_instruments, no_features = lib.artist("NoInstruments"), lib.artist("NoFeatures")
        t["no_instruments_done"] = lib.track(no_instruments, done=True)
        t["no_instruments"] = lib.track(no_instruments)
        seal_track(cur, AUTHOR, t["no_instruments"], MODEL, recording=str(uuid.uuid4()))
        t["no_features_done"] = lib.track(no_features, done=True)
        t["no_features"] = lib.track(no_features, done=True)
        cur.execute("DELETE FROM audio_features WHERE track_id = %s", (t["no_features"],))
    return t


@pytest.mark.parametrize("phantoms", [True, False])
def test_the_one_statement_partitions_as_the_reads_it_replaced(conn, phantoms):
    t = _seed(conn)
    if not phantoms:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO user_settings (key, value) VALUES ('discovery.phantom_layer', 'false')")
    old_core, old_bulk = _old_core_and_bulk(conn, phantoms)
    new = _new(conn, phantoms)
    assert {k for k, c in new.items() if c} == old_core
    assert {k for k, c in new.items() if not c} == old_bulk - old_core
    assert set(new) == old_core | old_bulk
    named = {v: k for k, v in t.items()}
    if phantoms:
        assert {named[k] for k, c in new.items() if c} == {
            "owned_done", "owned_gap", "owner_phantom", "listened_gap", "listener_phantom",
            "hqp_gap", "both"}
        assert {named[k] for k, c in new.items() if not c} == {
            "skipped_gap", "stranger_gap", "stranger_done", "complete_and_stranger", "partial",
            "guest_and_stranger_done", "no_instruments_done", "no_instruments", "no_features_done",
            "no_features"}
        assert t["both"] in old_core & old_bulk                     # it was asked twice
    else:
        assert {named[k] for k in new} == {"owned_done", "owned_gap", "listened_gap", "hqp_gap"}
        assert all(new.values())


def test_the_artist_sets_stay_hashed_where_the_planner_thinks_the_library_large(conn):
    """The engaged set is a hashed subplan whatever the planner thinks of the
    library's size (sync_queries.GAP_SET_SESSION): statistics of 4 M
    track_artists rows, 500 k artists and 1 M owned files, at the launcher's
    stock work_mem. (The complete set's estimate passes through a scalar
    subquery's IS NULL, a fixed 0.5 %: it never reaches the cliff.)"""
    _seed(conn)
    explain = "EXPLAIN (VERBOSE) " + sync_queries.gap_tracks_sql(True)
    with conn.cursor() as cur:
        def hashed() -> int:
            cur.execute(explain)
            plan = "\n".join(r[0] for r in cur.fetchall())          # a subplan per set, named once
            return len(set(re.findall(r"ta\.artist_id = \(hashed SubPlan (\d+)\)", plan)))
        try:
            for table, rows in (("track_artists", 4_000_000), ("media_files", 1_000_000)):
                cur.execute("""SELECT pg_restore_relation_stats(
                                   'schemaname', 'public', 'relname', %s::text,
                                   'relpages', greatest(pg_relation_size(%s::regclass) / 8192, 1)::integer,
                                   'reltuples', %s::real)""", (table, table, rows))
            cur.execute("""SELECT pg_restore_attribute_stats(
                               'schemaname', 'public', 'relname', 'track_artists', 'attname', 'artist_id',
                               'inherited', false, 'n_distinct', 500000::real)""")
            cur.execute("SET work_mem = '4MB'")
            assert hashed() < 2                              # the planner's own answer: rescan per row
            cur.execute(sync_queries.GAP_SET_SESSION)
            assert hashed() == 2
        finally:
            cur.execute("RESET work_mem; RESET hash_mem_multiplier; ANALYZE track_artists, media_files")


def test_the_rare_search_names_the_artists_the_search_from_track_artists_named(conn):
    _seed(conn)
    with conn.cursor() as cur:
        for name, listeners in (("Owner", 10), ("Listener", 5), ("Stranger", 1)):
            cur.execute("""INSERT INTO artist_bios (artist_id, source, listeners)
                           SELECT id, 'lastfm', %s FROM artists WHERE name = %s""", (listeners, name))
        cur.execute(_OLD_RARE)
        old = [r[0] for r in cur.fetchall()]
        cur.execute("SELECT name FROM artists WHERE id = ANY(%s::uuid[])", (old,))
        assert {r[0] for r in cur.fetchall()} == {"Owner", "Listener", "Hqp"}
    assert sync_queries.get_rare_search_uuids(conn) == old          # the order too: rarest first
    with conn.cursor() as cur:                  # a bio of another source: no second row, no reorder
        cur.execute("""INSERT INTO artist_bios (artist_id, source, listeners)
                       SELECT id, 'other', 100 FROM artists WHERE name = 'Listener'""")
    assert sync_queries.get_rare_search_uuids(conn) == old


class _Statements:
    """Every statement a connection sends, as the server receives it."""

    def __init__(self):
        self.sent = []

    def write(self, text):
        self.sent.append(text)


def test_no_statement_carries_the_artist_set(conn, scratch_dsn, monkeypatch):
    """3 000 artists with a gap: as a literal the set alone is 117 KB; every
    statement the walk sends stays the size of its SQL."""
    with conn.cursor() as cur:
        lib = _Library(cur)
        owner = lib.artist("Owned")
        owned = lib.track(owner, owned=True)
        artists = [(str(uuid.uuid4()), f"a{n}") for n in range(3000)]
        psycopg2.extras.execute_values(cur, "INSERT INTO artists (id, name) VALUES %s", artists)
        tracks = [(str(uuid.uuid4()), "t") for _ in artists]
        psycopg2.extras.execute_values(cur, "INSERT INTO tracks (id, title) VALUES %s", tracks)
        psycopg2.extras.execute_values(
            cur, "INSERT INTO track_artists (track_id, artist_id, role) VALUES %s",
            [(t, a, "primary") for (t, _), (a, _) in zip(tracks, artists)])
        cur.execute("INSERT INTO track_artists (track_id, artist_id, role) VALUES (%s, %s, 'featured')",
                    (owned, artists[0][0]))                 # one stranger engaged
    log = _Statements()
    connect = psycopg2.connect

    def logged(*args, **kwargs):
        c = connect(*args, connection_factory=psycopg2.extras.LoggingConnection, **kwargs)
        c.initialize(log)
        return c

    monkeypatch.setattr(psycopg2, "connect", logged)
    walk = SimpleNamespace(db=lambda fn, *a: _now(fn(scratch_dsn, *a)), hold_for_reads=_yes,
                           searches_lyrics=lambda: False)
    plan = sync_walk._Plan(walk, lambda m: None)
    gaps = asyncio.run(plan.full())
    rare = sync_walk.rare_search_uuids(scratch_dsn)
    assert log.sent and max(len(s) for s in log.sent) < 8 * 1024, max(len(s) for s in log.sent)
    rows = [row for batch in gaps.batches() for row in batch]
    plan.close()
    assert len(rows) == gaps.total == 3001 and gaps.core_n == 2
    assert set(rare) == {owner, artists[0][0]}


async def _now(value):
    return value


async def _yes():
    return True


@pytest.mark.parametrize("phantoms", [True, False])
def test_the_runs_set_is_held_by_the_server_and_read_a_batch_at_a_time(conn, scratch_dsn, monkeypatch, phantoms):
    t = _seed(conn)
    with conn.cursor() as cur:
        lib = _Library(cur)                     # enough engaged rows that an order by chance is no pass
        more = lib.artist("More")
        for _ in range(8):
            lib.track(more, owned=True)
        if not phantoms:
            cur.execute("INSERT INTO user_settings (key, value) VALUES ('discovery.phantom_layer', 'false')")
    monkeypatch.setattr(sync_walk, "GAP_BATCH", 3)
    # a planner that keeps no order of its own (no index paths, sorting
    # last): the rows' order is the statement's
    unordered = psycopg2.extensions.make_dsn(scratch_dsn, options=(
        "-c enable_indexscan=off -c enable_indexonlyscan=off -c enable_bitmapscan=off -c enable_sort=off"))
    gaps = sync_walk.open_gaps(unordered)
    try:
        with gaps._conn.cursor() as cur:                   # the statement ran in its own session
            cur.execute("SELECT current_setting('work_mem'), current_setting('hash_mem_multiplier')")
            assert cur.fetchone() == ("4MB", "16")
        assert gaps.total == (25 if phantoms else 12) and gaps.core_n is None
        first = list(gaps.batches())
        assert max(len(b) for b in first) == 3 and gaps.core_n == (15 if phantoms else 12)
        # in track-id order, a hash of the music: which tracks share an
        # inventory request (sync_client._chunks) samples no engagement
        tracks = [r[0] for b in first for r in b]
        assert tracks == sorted(tracks)
        # nothing open between the reads: no transaction pins what the walk asks
        assert gaps._conn.get_transaction_status() == psycopg2.extensions.TRANSACTION_STATUS_IDLE
        with conn.cursor() as cur:                        # a change after the read is the next run's
            cur.execute("DELETE FROM tracks WHERE id = %s", (t["owned_gap"],))
        assert [r for b in gaps.batches() for r in b] == [r for b in first for r in b]
    finally:
        gaps.close()
    assert gaps._conn.closed
    assert t["owned_gap"] not in _new(conn, phantoms)
