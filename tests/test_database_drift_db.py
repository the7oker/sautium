"""The database's drift, said at the node's start (backend/db_migrate.py
say_database_drift): a database made under one collation version and run
under another, or a `vector` catalog newer than the library running it, is
said in the log and to support, and nothing is mended.

The judgement is pure logic; the reading and the report on a real PostgreSQL
— a throwaway database built from the migrations, its catalog rows set to
what a database made under another image would hold.
"""

import logging
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")
db_migrate = pytest.importorskip("db_migrate")


def test_drift_is_what_made_the_database_against_what_runs_it():
    drift = db_migrate.database_drift
    assert drift("2.36", "2.36", "0.8.7", "0.8.7") == {}
    assert drift("2.41", "2.36", "0.8.7", "0.8.7") == {"collation": {"made": "2.41", "actual": "2.36"}}
    # A version never recorded, or a provider with none (C), is no mismatch:
    # PostgreSQL's own rule at a connection
    assert drift(None, "2.36", "0.8.7", "0.8.7") == {}
    assert drift(None, None, None, None) == {}
    # An older catalog is the library's update, which serves it
    assert drift("2.36", "2.36", "0.8.0", "0.8.7") == {}
    assert drift("2.36", "2.36", "1.0.0", "0.8.7") == {"vector": {"catalog": "1.0.0", "library": "0.8.7"}}
    assert drift("2.36", "2.36", "0.10.0", "0.9.0") == {"vector": {"catalog": "0.10.0", "library": "0.9.0"}}
    assert drift("2.36", "2.36", "0.8.7", None) == {"vector": {"catalog": "0.8.7", "library": None}}


def _events(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT detail FROM diag_events WHERE kind = 'database.drift'")
        return [row[0] for row in cur.fetchall()]


def test_a_drifted_database_is_said_and_left_as_it_is(scratch_dsn, caplog):
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    try:
        caplog.set_level(logging.INFO, logger="db_migrate")
        assert db_migrate.say_database_drift(scratch_dsn) == {}
        assert _events(conn) == [] and not [r for r in caplog.records if r.name == "db_migrate"
                                             and r.levelno >= logging.WARNING]

        with conn.cursor() as cur:
            cur.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
            if not cur.fetchone()[0]:
                pytest.skip("setting the catalog's rows needs a superuser")
            cur.execute("""SELECT pg_database_collation_actual_version(oid),
                                  (SELECT default_version FROM pg_available_extensions WHERE name = 'vector')
                             FROM pg_database WHERE datname = current_database()""")
            actual, library = cur.fetchone()
            # What a database made from another image holds
            cur.execute("UPDATE pg_database SET datcollversion = '0.1' WHERE datname = current_database()")
            cur.execute("UPDATE pg_extension SET extversion = '99.0.0' WHERE extname = 'vector'")

        drift = db_migrate.say_database_drift(scratch_dsn)
        assert drift == {"collation": {"made": "0.1", "actual": actual},
                         "vector": {"catalog": "99.0.0", "library": library}}
        said = [r.getMessage() for r in caplog.records if r.name == "db_migrate" and r.levelno == logging.WARNING]
        assert said == [
            f"the database was made under collation version 0.1 and its server sorts by {actual}: its text "
            "indexes can miss or misorder rows until they are rebuilt (REINDEX, then ALTER DATABASE … "
            "REFRESH COLLATION VERSION) — a step the node never takes by itself",
            f"the database's vector extension is 99.0.0 and its library {library}: the extension may name "
            "functions the library running it does not have"]
        [event] = _events(conn)
        assert event == {**drift, "server": event["server"]} and event["server"].startswith("18.")
        # Nothing mended: the catalog says what it said
        with conn.cursor() as cur:
            cur.execute("""SELECT datcollversion, (SELECT extversion FROM pg_extension WHERE extname = 'vector')
                             FROM pg_database WHERE datname = current_database()""")
            assert cur.fetchone() == ("0.1", "99.0.0")
    finally:
        conn.close()
