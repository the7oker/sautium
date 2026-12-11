"""What a crash recovery takes from autovacuum, given back
(backend/db_migrate.py recover_maintenance, start_maintenance), the churned
tables' autovacuum settings (delta 106) and the rebuild of the character(n)
btree indexes (DB-MAINT-1).

On a real PostgreSQL — a throwaway database built from the migrations. The
recovery itself is real too: the suite's cluster is crashed (a backend
killed by SIGKILL, so the postmaster runs a crash recovery), but only a
cluster that holds nothing but the suite's throwaway databases and no
session but the test's own, as the lab's per-worker clusters do between
tests; elsewhere that test skips. Skipped where there is no cluster.
"""

import logging
import os
import queue
import re
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
BACKEND = REPO / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")
db_migrate = pytest.importorskip("db_migrate")

from desktop.p2p import load_meter  # noqa: E402

PG = dict(host=os.environ.get("SAUTIUM_TEST_PGHOST", "postgres"),
          port=int(os.environ.get("SAUTIUM_TEST_PGPORT", "5432")),
          user=os.environ.get("SAUTIUM_TEST_PGUSER", "musicai"),
          password=os.environ.get("SAUTIUM_TEST_PGPASSWORD", "supervisor"))
DBNAME = "sautium_recover_maintenance_test"
DELTA = REPO / "desktop" / "migrations" / "106_db_maint.sql"
WAIT = 30.0

# The suite's throwaway databases (conftest's session and scratch ones, a
# module's own): a cluster holding any other is a node's, never crashed
THROWAWAY = re.compile(r"^(postgres|template[01]|sautium_pytest.*|sautium_test_.*|sautium_.*_test)$")

AUTOVACUUM = {
    "track_artists": (0.01, 0.01, 0.005),
    "tracks": (0.01, 0.01, 0.005),
    "album_tracks": (0.01, 0.01, 0.005),
    "albums": (0.05, 0.05, 0.02),
    "album_genres": (0.05, 0.05, 0.02),
    "media_files": (0.05, 0.05, 0.02),
    "embeddings": (0.05, 0.05, 0.02),
    "listening_history": (0.05, 0.05, 0.02),
    "embedding_segments": (0.1, 0.1, 0.05),
}


def _connect(dbname: str, timeout: float = 0.0):
    """A connection, autocommit; with `timeout`, asked again until the
    cluster accepts one — after a crash it is down while it recovers."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            conn = psycopg2.connect(dbname=dbname, connect_timeout=5, **PG)
            break
        except psycopg2.OperationalError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.2)
    conn.autocommit = True
    return conn


@pytest.fixture
def dsn():
    try:
        admin = _connect("postgres")
    except psycopg2.OperationalError as e:
        pytest.skip(f"no PostgreSQL for the maintenance test: {e}")
    from desktop import db_init, node_backup as nb
    nb._drop_database(admin, DBNAME)
    with admin.cursor() as cur:
        cur.execute(f"CREATE DATABASE {DBNAME}")
    admin.close()
    conn = psycopg2.connect(dbname=DBNAME, **PG)
    db_init.apply_migrations(conn)
    conn.commit()
    conn.close()
    yield f"postgresql://{PG['user']}:{PG['password']}@{PG['host']}:{PG['port']}/{DBNAME}"
    admin = _connect("postgres", timeout=60)
    nb._drop_database(admin, DBNAME)
    admin.close()


def _one(cur, query, params=None):
    cur.execute(query, params)
    return cur.fetchone()[0]


def _unanalyzed(cur) -> int:
    return _one(cur, """SELECT count(*) FROM pg_stat_user_tables
                        WHERE last_analyze IS NULL AND last_autoanalyze IS NULL""")


def _vacuumed(cur) -> set:
    cur.execute("""SELECT relname FROM pg_stat_user_tables
                   WHERE relname = ANY(%s) AND last_vacuum IS NOT NULL""", (list(AUTOVACUUM),))
    return {r[0] for r in cur.fetchall()}


# ─── the schema ──────────────────────────────────────────────────────────

def test_the_churned_tables_carry_their_autovacuum_and_the_delta_runs_again_as_a_no_op(dsn):
    def reloptions(cur) -> dict:
        cur.execute("SELECT relname, reloptions FROM pg_class "
                    "WHERE relkind = 'r' AND reloptions IS NOT NULL AND relnamespace = 'public'::regnamespace")
        return dict(cur.fetchall())

    expected = {t: [f"autovacuum_vacuum_scale_factor={v}", f"autovacuum_vacuum_insert_scale_factor={i}",
                    f"autovacuum_analyze_scale_factor={a}"] for t, (v, i, a) in AUTOVACUUM.items()}
    delta = DELTA.read_text(encoding="utf-8")
    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    with conn.cursor() as cur:
        assert reloptions(cur) == expected
        cur.execute(delta)
        cur.execute(delta)
        assert reloptions(cur) == expected
    conn.close()
    baseline = (REPO / "desktop" / "migrations" / "001_initial.sql").read_text(encoding="utf-8")
    block = delta[delta.index("ALTER TABLE track_artists"):].strip()
    assert block.count("ALTER TABLE") == len(AUTOVACUUM) and block in baseline


# The master's eleven amcheck flagged (QUERY-AUDIT-1 § 5) and sync_refusals_pkey,
# built there after the rescinding minor
FLAGGED = {"signing_batches_pkey", "sync_refusals_pkey", "idx_slice_index_author", "idx_slice_index_relay",
           "idx_slice_index_payload", "uq_slice_evidence_event", "idx_slice_evidence_author",
           "idx_slice_evidence_relay", "slice_tally_pkey", "slice_penalties_pkey", "slice_clashes_pkey",
           "slice_clash_wins_pkey"}


def test_every_character_n_btree_is_rebuilt_in_place_and_a_second_rebuild_finds_the_same(dsn):
    conn = psycopg2.connect(dsn)
    with conn.cursor() as cur:
        def files() -> dict:
            cur.execute(db_migrate._BPCHAR_BTREES_SQL)
            names = [n for _, n in cur.fetchall()]
            cur.execute("SELECT c.relname, c.relfilenode FROM pg_class c JOIN pg_index i ON i.indexrelid = c.oid "
                        "WHERE c.relname = ANY(%s) AND i.indisvalid", (names,))
            return dict(cur.fetchall())

        before = files()
        conn.commit()
        assert FLAGGED <= set(before)
        assert db_migrate._rebuild_bpchar_btrees(conn) == len(before)
        after = files()
        assert set(after) == set(before) and all(after[n] != before[n] for n in before)
        # Its own transaction state given back: the runner's steps go on in one
        assert conn.autocommit is False
        conn.commit()
        assert db_migrate._rebuild_bpchar_btrees(conn) == len(before) and set(files()) == set(before)
    conn.close()


# ─── the pass ────────────────────────────────────────────────────────────

def test_every_table_without_an_analysis_on_record_is_analyzed_once(dsn, monkeypatch):
    monkeypatch.setattr(db_migrate, "stats_lost", lambda cur: False)
    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'Sade'), (%s, 'Yello')",
                    (str(uuid.uuid4()), str(uuid.uuid4())))
        unrecorded = _unanalyzed(cur)
        assert unrecorded > 0

        # No statistics lost: nothing is vacuumed
        assert db_migrate.recover_maintenance(dsn) == {"analyzed": unrecorded, "vacuumed": 0}

        assert _one(cur, "SELECT count(*) FROM pg_stats WHERE tablename = 'artists'") > 0
        # Recorded now: the next start — a clean one — has nothing to do.
        assert db_migrate.recover_maintenance(dsn) == {"analyzed": 0, "vacuumed": 0}
    conn.close()


def test_after_lost_statistics_each_churned_table_unvacuumed_since_is_vacuumed_once(dsn, monkeypatch):
    """A backend started again during a pass, or after autovacuum came first,
    goes on with the tables left; a pass after the last has nothing to do —
    the statistics still read as lost for the server's life."""
    monkeypatch.setattr(db_migrate, "stats_lost", lambda cur: True)
    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    with conn.cursor() as cur:
        assert _vacuumed(cur) == set()
        for table in ("tracks", "media_files", "embedding_segments"):
            cur.execute(f"VACUUM {table}")
        out = db_migrate.recover_maintenance(dsn)
        assert out["vacuumed"] == len(AUTOVACUUM) - 3 and _vacuumed(cur) == set(AUTOVACUUM)
        assert _unanalyzed(cur) == 0
        assert db_migrate.recover_maintenance(dsn) == {"analyzed": 0, "vacuumed": 0}
    conn.close()


def test_the_pass_waits_before_every_table_while_hqplayer_plays_and_through_the_quiet_hours(
        dsn, monkeypatch, caplog):
    monkeypatch.setattr(db_migrate, "stats_lost", lambda cur: True)
    caplog.set_level(logging.INFO, logger="db_migrate")
    holds = []
    held = db_migrate._held
    monkeypatch.setattr(db_migrate, "_held", lambda stop: holds.append(1) or held(stop))
    switch = load_meter.listening
    switch.set(True)
    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    cur = conn.cursor()
    unrecorded = _unanalyzed(cur)
    said = []
    result = {}
    pass_ = threading.Thread(target=lambda: result.update(db_migrate.recover_maintenance(dsn)))

    def told(text) -> bool:
        deadline = time.monotonic() + WAIT
        while time.monotonic() < deadline:
            said[:] = [r.getMessage() for r in caplog.records if r.name == "db_migrate"]
            if f"database maintenance: {text}" in said:
                return True
            time.sleep(0.02)
        return False

    pass_.start()
    try:
        assert told(load_meter.LISTENING_WAIT), said
        assert _unanalyzed(cur) == unrecorded and _vacuumed(cur) == set()
        # The music stops inside the quiet hours: the pass waits on, and says why
        switch.set_quiet("08:00")
        switch.set(False)
        assert told(load_meter.QUIET_WAIT.format(end="08:00")), said
        assert pass_.is_alive()
        assert _unanalyzed(cur) == unrecorded and _vacuumed(cur) == set()
        switch.set_quiet(None)
        pass_.join(WAIT)
        assert not pass_.is_alive()
        # The churned tables are analyzed by their vacuum, not before it
        assert result == {"analyzed": unrecorded - len(AUTOVACUUM), "vacuumed": len(AUTOVACUUM)}
        # A wait before every table, and before each stage's ask that found none
        assert len(holds) == unrecorded + 2
    finally:
        switch.close()
        pass_.join(WAIT)
        conn.close()


def test_a_stopping_node_ends_the_pass_before_its_next_table(dsn, monkeypatch):
    monkeypatch.setattr(db_migrate, "stats_lost", lambda cur: True)
    assert db_migrate.recover_maintenance(dsn, stop=lambda: True) == {"analyzed": 0, "vacuumed": 0}
    load_meter.listening.close()
    assert db_migrate.recover_maintenance(dsn) == {"analyzed": 0, "vacuumed": 0}


# ─── the recovery ────────────────────────────────────────────────────────

def test_a_crash_recovery_the_backend_lives_through_is_read_and_given_back_at_the_reconnect(dsn, monkeypatch):
    """The cluster crashed for real: its statistics are discarded, every
    shared counter reads as reset after the server's start, each table's
    vacuum and analysis on record are gone. The maintenance listener's
    connection goes with it, and its reconnect runs the pass, which puts
    them back, once."""
    from config import settings
    # db_pool's connections to the session's database would die with the
    # crash, as the ORM's pooled ones: none is left for the next file to take
    db_pool = sys.modules.get("db_pool")
    if db_pool is not None:
        db_pool.close_pool()
    database = sys.modules.get("database")
    if database is not None:
        database.engine.dispose()
    admin = _connect("postgres")
    with admin.cursor() as cur:
        cur.execute("SELECT datname FROM pg_database")
        others = [d for (d,) in cur.fetchall() if not THROWAWAY.match(d)]
        superuser = _one(cur, "SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
        sessions = _one(cur, "SELECT count(*) FROM pg_stat_activity "
                             "WHERE backend_type = 'client backend' AND pid <> pg_backend_pid()")
    admin.close()
    if others or not superuser or sessions:
        pytest.skip(f"not the suite's own cluster to crash now (databases {others}, superuser {superuser}, "
                    f"{sessions} other sessions)")

    conn = _connect(DBNAME)
    cur = conn.cursor()
    if db_migrate.stats_lost(cur):
        pytest.skip("the cluster's statistics were lost before this test crashed it (an earlier crash)")
    reset_before = _one(cur, "SELECT stats_reset FROM pg_stat_archiver")
    started = _one(cur, "SELECT pg_postmaster_start_time()")
    conn.close()

    monkeypatch.setattr(settings, "postgres_db", DBNAME)
    passes = queue.Queue()
    run = db_migrate.recover_maintenance
    monkeypatch.setattr(db_migrate, "recover_maintenance",
                        lambda dsn, stop: passes.put(run(dsn, stop=stop)))
    db_migrate.start_maintenance()
    try:
        # At the start: the analysis no table had, nothing lost to vacuum for
        first = passes.get(timeout=WAIT)
        assert first["analyzed"] > 0 and first["vacuumed"] == 0
        conn = _connect(DBNAME)
        with conn.cursor() as cur:
            cur.execute("VACUUM tracks")
            assert _vacuumed(cur) == {"tracks"} and _unanalyzed(cur) == 0
            # The shell COPY runs is the backend's child: SIGKILL to the
            # backend, and the postmaster ends every session and recovers
            # from the WAL
            with pytest.raises(psycopg2.OperationalError):
                cur.execute("COPY (SELECT 1) TO PROGRAM 'kill -9 $PPID'")
        conn.close()

        again = passes.get(timeout=60)
        assert again["analyzed"] > 0 and again["vacuumed"] == len(AUTOVACUUM)
        conn = _connect(DBNAME)
        with conn.cursor() as cur:
            assert db_migrate.stats_lost(cur) is True
            assert _one(cur, "SELECT stats_reset FROM pg_stat_archiver") > max(reset_before, started)
            assert _vacuumed(cur) == set(AUTOVACUUM) and _unanalyzed(cur) == 0
            # The fact holds while this server runs; what was done is each table's
            assert run(dsn) == {"analyzed": 0, "vacuumed": 0}
        conn.close()
    finally:
        db_migrate.stop_maintenance()
