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


def _by_hand(cur) -> int:
    """Tables an ANALYZE or VACUUM (ANALYZE) of a session has analyzed:
    autovacuum, at work on the same cluster, writes last_autoanalyze alone —
    and a table it reaches first is not the pass's to do."""
    return _one(cur, "SELECT count(*) FROM pg_stat_user_tables WHERE last_analyze IS NOT NULL")


def _vacuumed_by_autovacuum_alone(cur) -> int:
    return _one(cur, """SELECT count(*) FROM pg_stat_user_tables
                        WHERE relname = ANY(%s) AND last_vacuum IS NULL AND last_autovacuum IS NOT NULL""",
                (list(AUTOVACUUM),))


def _others(cur) -> int:
    """The cluster's client sessions other than `cur`'s."""
    return _one(cur, "SELECT count(*) FROM pg_stat_activity "
                     "WHERE backend_type = 'client backend' AND pid <> pg_backend_pid()")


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
NONE = {"rebuilt": 0, "analyzed": 0, "vacuumed": 0}


def _btrees(cur) -> dict:
    """The character(n) btree indexes the pass rebuilds, by name: their files."""
    cur.execute(f"""SELECT b.relname, c.relfilenode FROM ({db_migrate._BPCHAR_BTREES_SQL}) AS b(key, nspname, relname)
                    JOIN pg_class c ON c.relname = b.relname AND c.relnamespace = 'public'::regnamespace""")
    return dict(cur.fetchall())


def _leftovers(cur) -> list:
    cur.execute(db_migrate._REINDEX_LEFTOVERS_SQL)
    return [r[1] for r in cur.fetchall()]


def test_every_character_n_btree_is_rebuilt_once_under_a_server_version(dsn, monkeypatch):
    """In place, by name; a failed rebuild's leftover copy dropped first; then
    the version's marker, and the next pass rebuilds nothing."""
    monkeypatch.setattr(db_migrate, "stats_lost", lambda cur: False)
    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    with conn.cursor() as cur:
        # What a REINDEX CONCURRENTLY that failed leaves: an invalid copy
        cur.execute("CREATE TABLE dbm_probe (x integer)")
        cur.execute("INSERT INTO dbm_probe VALUES (1), (1)")
        with pytest.raises(psycopg2.errors.UniqueViolation):
            cur.execute("CREATE UNIQUE INDEX CONCURRENTLY dbm_probe_x_ccnew ON dbm_probe (x)")
        assert _leftovers(cur) == ["dbm_probe_x_ccnew"]
        before = _btrees(cur)
        assert FLAGGED <= set(before)

        assert db_migrate.recover_maintenance(dsn)["rebuilt"] == len(before)
        after = _btrees(cur)
        assert set(after) == set(before) and all(after[n] != before[n] for n in before)
        assert _leftovers(cur) == []
        assert _one(cur, "SELECT count(*) FROM _schema_migrations "
                         "WHERE filename = 'bpchar_btrees_' || current_setting('server_version_num')") == 1
        assert db_migrate.recover_maintenance(dsn) == NONE and _btrees(cur) == after
    conn.close()


# ─── the pass ────────────────────────────────────────────────────────────

def test_every_table_without_an_analysis_on_record_is_analyzed_once(dsn, monkeypatch):
    monkeypatch.setattr(db_migrate, "stats_lost", lambda cur: False)
    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("INSERT INTO artists (id, name) VALUES (%s, 'Sade'), (%s, 'Yello')",
                    (str(uuid.uuid4()), str(uuid.uuid4())))
        unrecorded, hand = _unanalyzed(cur), _by_hand(cur)
        assert unrecorded > 0

        # No statistics lost: nothing is vacuumed
        out = db_migrate.recover_maintenance(dsn)
        assert out == {"rebuilt": len(_btrees(cur)), "analyzed": _by_hand(cur) - hand, "vacuumed": 0}
        assert out["analyzed"] <= unrecorded and _unanalyzed(cur) == 0

        assert _one(cur, "SELECT count(*) FROM pg_stats WHERE tablename = 'artists'") > 0
        # Recorded now: the next start — a clean one — has nothing to do.
        assert db_migrate.recover_maintenance(dsn) == NONE
    conn.close()


def test_another_sessions_temporary_table_is_not_the_passes_to_analyze(dsn, monkeypatch):
    """The launcher's role is no superuser: PostgreSQL refuses it the schema of
    another session's temporary tables, its own role's too, and the refusal
    ended the pass and its listener until a restart — at the first start of
    0.3.22 on a launcher's node, by the tables misnamed_albums_v1 left in a
    pooled session."""
    monkeypatch.setattr(db_migrate, "stats_lost", lambda cur: False)
    db_migrate.recover_maintenance(dsn)
    role = "sautium_maintenance_test"
    admin = psycopg2.connect(dsn)
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute(f"DROP ROLE IF EXISTS {role}")
        cur.execute(f"CREATE ROLE {role} LOGIN NOSUPERUSER PASSWORD %s", (PG["password"],))
        try:
            cur.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {role}")
            cur.execute(f"GRANT TEMP ON DATABASE {DBNAME} TO {role}")
            own = f"postgresql://{role}:{PG['password']}@{PG['host']}:{PG['port']}/{DBNAME}"
            pooled = psycopg2.connect(own)
            pooled.autocommit = True
            with pooled.cursor() as canon:
                canon.execute("CREATE TEMP TABLE _recs AS SELECT 1 AS n")
            assert _until(lambda: _unanalyzed(cur) == 1)
            assert db_migrate.recover_maintenance(own) == NONE
            pooled.close()
        finally:
            cur.execute(f"DROP OWNED BY {role}")
            cur.execute(f"DROP ROLE {role}")
    admin.close()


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
        assert db_migrate.recover_maintenance(dsn) == NONE
    conn.close()


def test_a_failed_table_is_said_and_the_pass_goes_on(dsn, monkeypatch, caplog):
    """One item's failure never stops the run; the database going away does."""
    monkeypatch.setattr(db_migrate, "stats_lost", lambda cur: True)
    caplog.set_level(logging.INFO, logger="db_migrate")
    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    with conn.cursor() as cur:
        # A lock the pass's REINDEX waits for past its lock_timeout
        monkeypatch.setattr(db_migrate, "_LOCK_TIMEOUT", "200ms")
        holder = psycopg2.connect(dsn)
        with holder.cursor() as held:
            held.execute("LOCK TABLE signing_batches IN SHARE MODE")
            out = db_migrate.recover_maintenance(dsn)
        holder.rollback()
        holder.close()
        assert out["rebuilt"] < len(_btrees(cur)) and out["vacuumed"] == len(AUTOVACUUM)
        said = " ".join(r.getMessage() for r in caplog.records if r.name == "db_migrate")
        assert "REINDEX of signing_batches_pkey failed" in said and "signing_batches_pkey" in said.split(
            "left for another pass:")[1]
        # No marker for the version: the next pass rebuilds them again
        assert _one(cur, "SELECT count(*) FROM _schema_migrations "
                         "WHERE filename = 'bpchar_btrees_' || current_setting('server_version_num')") == 0
        assert db_migrate.recover_maintenance(dsn)["rebuilt"] == len(_btrees(cur))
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
    unrecorded, hand = _unanalyzed(cur), _by_hand(cur)
    btrees = len(_btrees(cur))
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
        assert _by_hand(cur) == hand and _vacuumed(cur) == set()
        # The music stops inside the quiet hours: the pass waits on, and says why
        switch.set_quiet("08:00")
        switch.set(False)
        assert told(load_meter.QUIET_WAIT.format(end="08:00")), said
        assert pass_.is_alive()
        assert _by_hand(cur) == hand and _vacuumed(cur) == set() and not _leftovers(cur)
        switch.set_quiet(None)
        pass_.join(WAIT)
        assert not pass_.is_alive()
        # The churned tables are analyzed by their vacuum, not before it;
        # what autovacuum reached during the waits is left to it
        vacuumed = len(AUTOVACUUM) - _vacuumed_by_autovacuum_alone(cur)
        assert result == {"rebuilt": btrees, "analyzed": _by_hand(cur) - hand - vacuumed, "vacuumed": vacuumed}
        assert result["analyzed"] <= unrecorded - len(AUTOVACUUM) and _unanalyzed(cur) == 0
        # A wait before every item, none where there was nothing to do
        assert len(holds) == btrees + result["analyzed"] + result["vacuumed"]
    finally:
        switch.close()
        pass_.join(WAIT)
        conn.close()


def test_a_stopping_node_ends_the_pass_before_its_next_table(dsn, monkeypatch):
    monkeypatch.setattr(db_migrate, "stats_lost", lambda cur: True)
    assert db_migrate.recover_maintenance(dsn, stop=lambda: True) == NONE
    load_meter.listening.close()
    assert db_migrate.recover_maintenance(dsn) == NONE


def _holds_tables(dbname: str) -> bool:
    conn = _connect(dbname)
    with conn.cursor() as cur:
        held = _one(cur, "SELECT EXISTS (SELECT FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                         "WHERE c.relkind IN ('r', 'p') AND n.nspname NOT IN ('pg_catalog', 'information_schema') "
                         "AND n.nspname NOT LIKE 'pg\\_toast%')")
    conn.close()
    return held


def _maintenance_sessions(cur) -> int:
    return _one(cur, "SELECT count(*) FROM pg_stat_activity WHERE application_name = %s",
                (db_migrate.MAINTENANCE_APP,))


def _until(pred, timeout=WAIT) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.05)
    return False


def test_the_backends_stop_ends_the_statement_under_way(dsn, monkeypatch):
    """A REINDEX waiting on a lock another session holds: the stop ends it in
    the server, and the listener's thread with it."""
    from config import settings
    monkeypatch.setattr(settings, "postgres_db", DBNAME)
    monkeypatch.setattr(db_migrate, "_LOCK_TIMEOUT", "120s")
    holder = _connect(DBNAME)
    holder.autocommit = False
    conn = _connect(DBNAME)
    cur = conn.cursor()
    with holder.cursor() as held:
        held.execute("LOCK TABLE signing_batches IN SHARE MODE")
    db_migrate.start_maintenance()
    try:
        assert _until(lambda: _one(cur, "SELECT count(*) FROM pg_stat_activity WHERE application_name = %s "
                                        "AND wait_event_type = 'Lock'", (db_migrate.MAINTENANCE_APP,)) == 1)
    finally:
        started = time.monotonic()
        db_migrate.stop_maintenance()
    assert time.monotonic() - started < 5
    assert not any(t.name == "database-maintenance" for t in threading.enumerate())
    assert _until(lambda: _maintenance_sessions(cur) == 0)
    holder.rollback()
    holder.close()
    conn.close()


def test_a_stop_that_falls_between_two_statements_is_kept(dsn, monkeypatch):
    """The pass asked whether the node stops, was told no, and the stop comes
    before its next statement reaches the server: that one began after it and
    ran to its end there, whatever became of the node (B-651)."""
    import db_pool
    from config import settings
    monkeypatch.setattr(settings, "postgres_db", DBNAME)
    monkeypatch.setattr(db_migrate, "_LOCK_TIMEOUT", "120s")
    ended = queue.Queue()
    run = db_migrate.recover_maintenance
    monkeypatch.setattr(db_migrate, "recover_maintenance", lambda dsn, stop: ended.put(run(dsn, stop=stop)))
    held, join = db_migrate._held, db_pool.Listener.stop
    asked, said = threading.Event(), threading.Event()

    def told_no(stop):
        over = held(stop)
        if not asked.is_set():
            asked.set()
            assert said.wait(WAIT)
        return over

    def after_the_word(listener):
        said.set()
        join(listener)

    monkeypatch.setattr(db_migrate, "_held", told_no)
    monkeypatch.setattr(db_pool.Listener, "stop", after_the_word)
    holder = _connect(DBNAME)
    holder.autocommit = False
    with holder.cursor() as cur:
        cur.execute("SELECT relid::regclass::text FROM pg_stat_user_tables")
        for (table,) in cur.fetchall():
            cur.execute(f"LOCK TABLE {table} IN SHARE UPDATE EXCLUSIVE MODE")
    db_migrate.start_maintenance()
    try:
        assert asked.wait(WAIT)
    finally:
        started = time.monotonic()
        db_migrate.stop_maintenance()
    assert time.monotonic() - started < 5
    conn = _connect(DBNAME)
    assert _maintenance_sessions(conn.cursor()) == 0
    assert ended.get(timeout=WAIT) == NONE
    assert not any(t.name == "database-maintenance" for t in threading.enumerate())
    holder.rollback()
    holder.close()
    conn.close()


def test_a_start_ends_the_maintenance_session_a_stopped_backend_left(dsn):
    left = psycopg2.connect(dsn, application_name=db_migrate.MAINTENANCE_APP)
    left.autocommit = True
    ended = []

    def sleeps():
        try:
            left.cursor().execute("SELECT pg_sleep(60)")
        except psycopg2.OperationalError as e:
            ended.append(e)

    sleeper = threading.Thread(target=sleeps)
    sleeper.start()
    conn = _connect(DBNAME)
    cur = conn.cursor()
    assert _until(lambda: _maintenance_sessions(cur) == 1)
    assert db_migrate._end_maintenance_sessions(conn) == 1
    sleeper.join(WAIT)
    assert ended and _maintenance_sessions(cur) == 0
    conn.close()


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
        named = [d for (d,) in cur.fetchall() if not THROWAWAY.match(d)]
        superuser = _one(cur, "SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
        restarts = _one(cur, "SELECT current_setting('restart_after_crash') = 'on'")
        sessions = _others(cur)
    admin.close()
    # A database the suite did not name may still be nothing: the image's
    # entrypoint makes one after the role, and it holds no table
    others = [d for d in named if _holds_tables(d)]
    if others or not superuser or not restarts or sessions:
        pytest.skip(f"not the suite's own cluster to crash now (databases {others}, superuser {superuser}, "
                    f"restart after a crash {restarts}, {sessions} other sessions)")

    conn = _connect(DBNAME)
    cur = conn.cursor()
    # A cluster this test crashed before reads as lost until a clean restart
    lost_before = db_migrate.stats_lost(cur)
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
        assert first["rebuilt"] > 0 and first["analyzed"] > 0 and first["vacuumed"] == (len(AUTOVACUUM) if lost_before else 0)
        conn = _connect(DBNAME)
        with conn.cursor() as cur:
            cur.execute("VACUUM tracks")
            assert _vacuumed(cur) == (set(AUTOVACUUM) if lost_before else {"tracks"})
            assert _unanalyzed(cur) == 0
            # No session came meanwhile but this one and the listener's (the
            # first pass's own may still be ending)
            _until(lambda: _maintenance_sessions(cur) == 0)
            if _others(cur) != 1:
                pytest.skip("another session came to the cluster: not crashed")
            # The shell COPY runs is the backend's child: SIGKILL to the
            # backend, and the postmaster ends every session and recovers
            # from the WAL
            with pytest.raises(psycopg2.OperationalError):
                cur.execute("COPY (SELECT 1) TO PROGRAM 'kill -9 $PPID'")
        conn.close()

        again = passes.get(timeout=60)
        # The marker survived the crash: nothing rebuilt again
        assert again["rebuilt"] == 0 and again["analyzed"] > 0 and again["vacuumed"] == len(AUTOVACUUM)
        conn = _connect(DBNAME)
        with conn.cursor() as cur:
            assert db_migrate.stats_lost(cur) is True
            assert _one(cur, "SELECT stats_reset FROM pg_stat_archiver") > max(reset_before, started)
            assert _vacuumed(cur) == set(AUTOVACUUM) and _unanalyzed(cur) == 0
            # The fact holds while this server runs; what was done is each table's
            assert run(dsn) == NONE
        conn.close()
    finally:
        db_migrate.stop_maintenance()


# ─── the order with ARTIST-KIN-1's rounds (B-405) ────────────────────────

class _Kin:
    """ARTIST-KIN-1's worker on the test's database, wired as the backend's
    start wires it — after start_maintenance, its wake told the rebuild's
    end. Its round is a snapshot of the database, as the real one's read;
    each is recorded with whether the rebuild was due when it began."""

    def __init__(self, dsn, monkeypatch, hold_until=None):
        artist_kin = pytest.importorskip("artist_kin")
        import device
        self.rounds = queue.Queue()
        # The worker consulted its gate: refused (a pass due) or let through
        self.refused = threading.Event()
        self.moved = threading.Event()
        self.snapshot_open = threading.Event()
        self.ran = threading.Event()

        def round_(**kw):
            due = db_migrate.rebuild_due()
            snapshot = psycopg2.connect(dsn)
            try:
                snapshot.set_session(isolation_level="REPEATABLE READ")
                with snapshot.cursor() as cur:
                    cur.execute("SELECT count(*) FROM artists")
                self.snapshot_open.set()
                self.moved.set()
                if hold_until is not None:
                    hold_until.wait(WAIT)
            finally:
                snapshot.close()
            self.rounds.put(due)
            self.ran.set()
            return artist_kin.Round()

        settled = artist_kin._settled

        def settled_():
            answer = settled()
            if not answer:
                self.refused.set()
                self.moved.set()
            return answer

        monkeypatch.setattr(artist_kin, "run_round", round_)
        monkeypatch.setattr(artist_kin, "_settled", settled_)
        monkeypatch.setattr(device, "_lane", device._Lane())
        self.worker = artist_kin.ArtistKin()
        monkeypatch.setitem(db_migrate._on_rebuild_over, "artist_kin", self.worker.wake)

    def start(self):
        self.worker.start()

    def stop(self):
        self.worker.stop()
        self.worker._thread.join(WAIT)


def _first_start(monkeypatch):
    """The backend's start, against the test's database."""
    from config import settings
    monkeypatch.setattr(settings, "postgres_db", DBNAME)
    monkeypatch.setattr(db_migrate, "stats_lost", lambda cur: False)


def test_a_kin_round_waits_while_the_rebuild_is_under_way_and_starts_at_its_end(dsn, monkeypatch):
    _first_start(monkeypatch)
    passes = queue.Queue()
    monkeypatch.setattr(db_migrate, "_LOCK_TIMEOUT", "120s")
    run = db_migrate.recover_maintenance
    monkeypatch.setattr(db_migrate, "recover_maintenance", lambda dsn, stop: passes.put(run(dsn, stop=stop)))
    kin = _Kin(dsn, monkeypatch)
    holder = _connect(DBNAME)
    holder.autocommit = False
    conn = _connect(DBNAME)
    cur = conn.cursor()
    total = len(_btrees(cur))
    with holder.cursor() as held:
        held.execute("LOCK TABLE signing_batches IN SHARE MODE")
    db_migrate.start_maintenance()
    kin.start()
    try:
        # The pass's REINDEX waits on a lock; the worker's first word (its
        # listener's connect) finds the pass under way and runs nothing
        assert _until(lambda: _one(cur, "SELECT count(*) FROM pg_stat_activity WHERE application_name = %s "
                                        "AND wait_event_type = 'Lock'", (db_migrate.MAINTENANCE_APP,)) == 1)
        assert kin.refused.wait(WAIT)
        assert db_migrate.rebuild_due() and kin.rounds.empty()
        # The lock goes, the rebuild ends — and its end is the round's word
        holder.rollback()
        assert passes.get(timeout=WAIT)["rebuilt"] == total
        assert kin.rounds.get(timeout=WAIT) is False
        assert not db_migrate.rebuild_due()
    finally:
        kin.stop()
        db_migrate.stop_maintenance()
        holder.close()
        conn.close()


def test_a_pass_a_bug_ends_still_lets_the_kin_round_go(dsn, monkeypatch):
    """The listener ends with the bug, said as its own; the rebuild is no
    longer due and its end wakes the worker."""
    import db_pool
    _first_start(monkeypatch)
    stopped = []
    monkeypatch.setattr(db_pool, "listen_stopped", lambda name, channels, e: stopped.append((name, type(e))))
    monkeypatch.setattr(db_pool, "diag_record", lambda kind, detail: None)
    kin = _Kin(dsn, monkeypatch)
    refused = queue.Queue()

    def broken(dsn, stop):
        # The worker's first word comes while the pass is under way
        refused.put(kin.refused.wait(WAIT))
        raise RuntimeError("a bug in the pass")

    monkeypatch.setattr(db_migrate, "recover_maintenance", broken)
    db_migrate.start_maintenance()
    kin.start()
    try:
        assert refused.get(timeout=WAIT) is True
        assert kin.rounds.get(timeout=WAIT) is False
        assert not db_migrate.rebuild_due()
        assert _until(lambda: stopped == [("database-maintenance", RuntimeError)])
    finally:
        kin.stop()
        db_migrate.stop_maintenance()


def test_a_pass_the_database_ends_lets_the_rebuild_go_and_its_error_goes_to_the_listener(monkeypatch):
    """The database away: the listener makes the pass again on a new
    connection (its sweep's retry), and meanwhile nothing waits on it."""
    woken = []
    monkeypatch.setitem(db_migrate._on_rebuild_over, "probe", lambda: woken.append(db_migrate.rebuild_due()))

    def away(dsn, stop):
        assert db_migrate.rebuild_due()
        raise psycopg2.OperationalError("server closed the connection unexpectedly")

    monkeypatch.setattr(db_migrate, "recover_maintenance", away)
    with pytest.raises(psycopg2.OperationalError):
        db_migrate._pass(lambda: False)
    assert woken == [False] and not db_migrate.rebuild_due()


@pytest.mark.parametrize("ordered", [True, False], ids=["kin-waits", "unordered"])
def test_every_rebuild_completes_on_a_first_start_where_kin_would_open_its_snapshot_first(
        dsn, monkeypatch, ordered):
    """REL-039 F1: the kin round's snapshot is open before the pass reaches
    its REINDEXes. Unordered (the gate taken away), each REINDEX CONCURRENTLY
    waits for that snapshot past the lock_timeout and no marker is written;
    ordered, the round waits for the pass and every rebuild completes."""
    _first_start(monkeypatch)
    passes = queue.Queue()
    monkeypatch.setattr(db_migrate, "_LOCK_TIMEOUT", "1s")
    ended = threading.Event()
    kin = _Kin(dsn, monkeypatch, hold_until=ended)
    if not ordered:
        monkeypatch.setattr(db_migrate, "rebuild_due", lambda: False)
    run = db_migrate.recover_maintenance

    def after_kin(dsn, stop):
        # The pass's connect is late: the worker has moved first — opened
        # its round's snapshot, or found the pass due
        assert kin.moved.wait(WAIT)
        try:
            passes.put(run(dsn, stop=stop))
        finally:
            ended.set()

    monkeypatch.setattr(db_migrate, "recover_maintenance", after_kin)
    conn = _connect(DBNAME)
    cur = conn.cursor()
    total = len(_btrees(cur))
    assert total == len(FLAGGED)
    db_migrate.start_maintenance()
    kin.start()
    try:
        done = passes.get(timeout=WAIT + total * 5)
        marked = _one(cur, "SELECT count(*) FROM _schema_migrations "
                           "WHERE filename = 'bpchar_btrees_' || current_setting('server_version_num')")
        if ordered:
            assert done["rebuilt"] == total and marked == 1
            assert kin.refused.is_set() and kin.rounds.get(timeout=WAIT) is False
        else:
            assert kin.snapshot_open.is_set() and done["rebuilt"] < total and marked == 0
    finally:
        ended.set()
        kin.stop()
        db_migrate.stop_maintenance()
        conn.close()


def test_a_listener_that_dies_in_its_connect_before_any_pass_lets_the_kin_round_go(dsn, monkeypatch):
    """Whatever ends the maintenance listener lets the rebuild's due go —
    here a bug in its connect, of no database's kind, before a pass ran."""
    import db_pool
    _first_start(monkeypatch)
    stopped = []
    monkeypatch.setattr(db_pool, "listen_stopped", lambda name, channels, e: stopped.append((name, type(e))))
    monkeypatch.setattr(db_pool, "diag_record", lambda kind, detail: None)
    passes = []
    monkeypatch.setattr(db_migrate, "recover_maintenance", lambda dsn, stop: passes.append(dsn))
    connect = psycopg2.connect

    def connect_(*args, **kw):
        if threading.current_thread().name == "database-maintenance":
            raise KeyError("a bug in the connect")
        return connect(*args, **kw)

    monkeypatch.setattr(psycopg2, "connect", connect_)
    kin = _Kin(dsn, monkeypatch)
    db_migrate.start_maintenance()
    kin.start()
    try:
        assert kin.rounds.get(timeout=WAIT) is False
        assert not db_migrate.rebuild_due() and passes == []
        assert _until(lambda: stopped == [("database-maintenance", KeyError)])
        # it let the round go as its last act: the thread itself is still on its way out
        assert _until(lambda: not any(t.name == "database-maintenance" for t in threading.enumerate()))
    finally:
        kin.stop()
        db_migrate.stop_maintenance()


def test_the_kin_round_goes_once_the_rebuild_is_over_not_after_a_crash_recoverys_vacuums(dsn, monkeypatch):
    """The analyses and vacuums after the rebuild wait on no snapshot: a
    round runs while they do, its word the rebuild stage's end."""
    _first_start(monkeypatch)
    monkeypatch.setattr(db_migrate, "stats_lost", lambda cur: True)
    kin = _Kin(dsn, monkeypatch)
    held = db_migrate._held
    seen = []

    def held_(stop):
        # Before each table after the rebuild: the round has run by now
        if not db_migrate.rebuild_due() and not seen:
            seen.append(kin.ran.wait(WAIT))
        return held(stop)

    monkeypatch.setattr(db_migrate, "_held", held_)
    passes = queue.Queue()
    run = db_migrate.recover_maintenance
    monkeypatch.setattr(db_migrate, "recover_maintenance", lambda dsn, stop: passes.put(run(dsn, stop=stop)))
    conn = _connect(DBNAME)
    cur = conn.cursor()
    total = len(_btrees(cur))
    db_migrate.start_maintenance()
    kin.start()
    try:
        done = passes.get(timeout=WAIT * 2)
        assert done["rebuilt"] == total and done["vacuumed"] > 0
        assert seen == [True]
        assert _one(cur, "SELECT count(*) FROM _schema_migrations "
                         "WHERE filename = 'bpchar_btrees_' || current_setting('server_version_num')") == 1
    finally:
        kin.stop()
        db_migrate.stop_maintenance()
        conn.close()


def test_a_pass_with_nothing_to_rebuild_lets_the_round_go_before_its_first_table(dsn, monkeypatch):
    monkeypatch.setattr(db_migrate, "stats_lost", lambda cur: False)
    assert db_migrate.recover_maintenance(dsn)["rebuilt"] > 0
    monkeypatch.setattr(db_migrate, "stats_lost", lambda cur: True)
    woken, due = [], []
    monkeypatch.setitem(db_migrate._on_rebuild_over, "probe", lambda: woken.append(1))
    held = db_migrate._held
    monkeypatch.setattr(db_migrate, "_held", lambda stop: due.append(db_migrate.rebuild_due()) or held(stop))
    monkeypatch.setattr(db_migrate, "_due", threading.Event())
    db_migrate._due.set()
    done = db_migrate.recover_maintenance(dsn)
    assert done["rebuilt"] == 0 and done["vacuumed"] > 0
    assert woken == [1] and due and not any(due)
