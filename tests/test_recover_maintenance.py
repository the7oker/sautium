"""What a crash recovery takes from autovacuum, given back
(backend/db_migrate.py recover_maintenance), and the churned tables'
autovacuum settings (delta 106, DB-MAINT-1).

On a real PostgreSQL — a throwaway database built from the migrations. The
recovery itself is real too: the suite's cluster is crashed (a backend
killed by SIGKILL, so the postmaster runs a crash recovery), but only a
cluster that holds nothing but the suite's throwaway databases, as the lab's
per-worker clusters do; elsewhere that test skips. Skipped where there is no
cluster.
"""

import logging
import os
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
    reindexed = re.findall(r"^REINDEX INDEX (\w+);$", delta, re.M)
    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    with conn.cursor() as cur:
        assert reloptions(cur) == expected
        cur.execute(delta)
        cur.execute(delta)
        assert reloptions(cur) == expected
        # Each named index is a btree with a character(n) key column and no
        # INCLUDE columns — the class PostgreSQL rescinded deduplication for —
        # and stays valid through its rebuilds
        cur.execute("""
            SELECT c.relname FROM pg_index i
              JOIN pg_class c ON c.oid = i.indexrelid
              JOIN pg_am am ON am.oid = c.relam
             WHERE c.relname = ANY(%s) AND am.amname = 'btree' AND i.indisvalid
               AND i.indnkeyatts = i.indnatts
               AND EXISTS (SELECT 1 FROM unnest(i.indkey) k
                             JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k
                            WHERE a.atttypid = 'bpchar'::regtype)""", (reindexed,))
        assert sorted(r[0] for r in cur.fetchall()) == sorted(reindexed) and len(reindexed) == 12
    conn.close()
    baseline = (REPO / "desktop" / "migrations" / "001_initial.sql").read_text(encoding="utf-8")
    block = delta[delta.index("ALTER TABLE track_artists"):delta.index("\n\n-- PostgreSQL's 2026")]
    assert block.count("ALTER TABLE") == len(AUTOVACUUM) and block in baseline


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
    goes on with the tables left; a pass after the last has nothing to do."""
    monkeypatch.setattr(db_migrate, "stats_lost", lambda cur: True)
    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    with conn.cursor() as cur:
        assert _vacuumed(cur) == set()
        for table in ("tracks", "media_files", "embedding_segments"):
            cur.execute(f"VACUUM {table}")
        out = db_migrate.recover_maintenance(dsn)
        assert out["vacuumed"] == len(AUTOVACUUM) - 3 and _vacuumed(cur) == set(AUTOVACUUM)
        assert db_migrate.recover_maintenance(dsn) == {"analyzed": 0, "vacuumed": 0}
    conn.close()


def test_the_pass_waits_while_hqplayer_plays_and_through_the_quiet_hours(dsn, monkeypatch, caplog):
    monkeypatch.setattr(db_migrate, "stats_lost", lambda cur: True)
    caplog.set_level(logging.INFO, logger="db_migrate")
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
        assert result == {"analyzed": unrecorded, "vacuumed": len(AUTOVACUUM)}
    finally:
        switch.close()
        pass_.join(WAIT)
        conn.close()


def test_a_stopping_node_ends_the_pass_before_its_next_table(dsn, monkeypatch):
    monkeypatch.setattr(db_migrate, "stats_lost", lambda cur: True)
    load_meter.listening.close()
    assert db_migrate.recover_maintenance(dsn) == {"analyzed": 0, "vacuumed": 0}


# ─── the recovery ────────────────────────────────────────────────────────

def test_a_crash_recovery_is_read_as_lost_statistics_and_the_pass_gives_them_back(dsn):
    """The cluster crashed for real: its statistics are discarded, every
    shared counter reads as reset after the server's start, each table's
    vacuum and analysis on record are gone — and the pass puts them back,
    once."""
    admin = _connect("postgres")
    with admin.cursor() as cur:
        cur.execute("SELECT datname FROM pg_database")
        others = [d for (d,) in cur.fetchall() if not THROWAWAY.match(d)]
        superuser = _one(cur, "SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
    admin.close()
    if others or not superuser:
        pytest.skip(f"not the suite's own cluster to crash (databases {others}, superuser {superuser})")

    conn = _connect(DBNAME)
    with conn.cursor() as cur:
        cur.execute("VACUUM (ANALYZE) tracks")
        assert db_migrate.stats_lost(cur) is False, \
            "the cluster's statistics were lost before this test crashed it (an earlier crash or reset)"
        reset_before = _one(cur, "SELECT stats_reset FROM pg_stat_archiver")
        started = _one(cur, "SELECT pg_postmaster_start_time()")
        assert _vacuumed(cur) == {"tracks"}
        # The shell COPY runs is the backend's child: SIGKILL to the backend,
        # and the postmaster ends every session and recovers from the WAL
        with pytest.raises(psycopg2.OperationalError):
            cur.execute("COPY (SELECT 1) TO PROGRAM 'kill -9 $PPID'")
    conn.close()
    # db_pool's connections to the session's database died with the crash:
    # the next file's first query must not take one
    db_pool = sys.modules.get("db_pool")
    if db_pool is not None:
        db_pool.close_pool()

    conn = _connect(DBNAME, timeout=60)
    with conn.cursor() as cur:
        assert db_migrate.stats_lost(cur) is True
        assert _one(cur, "SELECT stats_reset FROM pg_stat_archiver") > max(reset_before, started)
        assert _vacuumed(cur) == set() and _unanalyzed(cur) > 0

        out = db_migrate.recover_maintenance(dsn)
        assert out["analyzed"] > 0 and out["vacuumed"] == len(AUTOVACUUM)
        assert _vacuumed(cur) == set(AUTOVACUUM) and _unanalyzed(cur) == 0
        # The fact holds while this server runs; what was done is each table's
        assert db_migrate.stats_lost(cur) is True
        assert db_migrate.recover_maintenance(dsn) == {"analyzed": 0, "vacuumed": 0}
    conn.close()
