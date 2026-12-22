"""The database's drift, said at the node's start (backend/db_migrate.py
say_database_drift): a database made under one collation version and run
under another, or a `vector` catalog newer than the library running it, is
said in the log before anything writes and told to support once the
migrations ran (main.lifespan), and nothing is mended. The judgement is the
launcher's too (desktop/db_init.database_drift), which mends it before its
backend starts (tests/test_launcher_engine_db.py).

The judgement is pure logic; the reading and the words on a real PostgreSQL
— a throwaway database built from the migrations, its catalog rows set to
what a database made under another image would hold.
"""

import inspect
import logging
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")
db_migrate = pytest.importorskip("db_migrate")

from desktop import db_init  # noqa: E402


def test_drift_is_what_made_the_database_against_what_runs_it():
    drift = db_init.database_drift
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
    # A packager's suffix is no number of the version
    assert drift("2.36", "2.36", "0.9.0-dev", "0.9.0") == {}
    assert drift("2.36", "2.36", "1.0.0", "0.9.0-dev") == {"vector": {"catalog": "1.0.0", "library": "0.9.0-dev"}}


def test_the_start_says_it_before_the_migrations_and_reports_it_after(monkeypatch):
    monkeypatch.chdir(BACKEND)        # main mounts static/ relative to its directory
    import main
    start = inspect.getsource(main.lifespan)
    said, migrated = start.index("db_migrate.say_database_drift()"), start.index("db_migrate.apply_pending()")
    told = start.index('diag_record("database.drift", drift)')
    assert said < migrated < told


def test_a_database_restored_without_letters_is_said_in_one_line_and_reported_nowhere(scratch_dsn, caplog, monkeypatch):
    """A launcher's backup restored on a Docker node by a release before
    0.3.19 left its database under LC_CTYPE C."""
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
            if not cur.fetchone()[0]:
                pytest.skip("setting the catalog's rows needs a superuser")
            cur.execute("SELECT datctype FROM pg_database WHERE datname = current_database()")
            letters = cur.fetchone()[0]
            cur.execute("UPDATE pg_database SET datctype = 'C' WHERE datname = current_database()")
            try:
                caplog.set_level(logging.WARNING, logger="db_migrate")
                assert db_migrate.say_database_drift(scratch_dsn) == {}
                assert [r.getMessage() for r in caplog.records if r.name == "db_migrate"] == [
                    "the database was restored under LC_CTYPE C: fuzzy matching sees no letter outside ASCII "
                    "in it — a backup of this node restored on it makes the database anew with its server's "
                    "letters"]
                # On a launcher's own cluster, C's too, its start gives them
                caplog.clear()
                monkeypatch.setattr(db_init, "C_LETTERS", ("C", letters))
                assert db_migrate.say_database_drift(scratch_dsn) == {} and not caplog.records
            finally:
                cur.execute("UPDATE pg_database SET datctype = %s WHERE datname = current_database()", (letters,))
    finally:
        conn.close()


def test_a_drifted_database_is_said_and_left_as_it_is(scratch_dsn, caplog):
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    try:
        caplog.set_level(logging.INFO, logger="db_migrate")
        assert db_migrate.say_database_drift(scratch_dsn) == {}
        assert not [r for r in caplog.records if r.name == "db_migrate" and r.levelno >= logging.WARNING]

        with conn.cursor() as cur:
            cur.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
            if not cur.fetchone()[0]:
                pytest.skip("setting the catalog's rows needs a superuser")
            cur.execute("""SELECT pg_database_collation_actual_version(oid),
                                  (SELECT default_version FROM pg_available_extensions WHERE name = 'vector')
                             FROM pg_database WHERE datname = current_database()""")
            actual, library = cur.fetchone()
            if actual is None:
                pytest.skip("this server's collation has no version to drift from")
            # What a database made from another image holds
            cur.execute("UPDATE pg_database SET datcollversion = '0.1' WHERE datname = current_database()")
            cur.execute("UPDATE pg_extension SET extversion = '99.0.0' WHERE extname = 'vector'")

        detail = db_migrate.say_database_drift(scratch_dsn)
        assert detail == {"collation": {"made": "0.1", "actual": actual},
                          "vector": {"catalog": "99.0.0", "library": library},
                          "server": detail["server"]}
        assert detail["server"].startswith("18.")
        said = [r.getMessage() for r in caplog.records if r.name == "db_migrate" and r.levelno == logging.WARNING]
        assert said == [
            f"the database was made under collation version 0.1 and its server sorts by {actual}: its text "
            "indexes can miss or misorder rows until they are rebuilt (REINDEX, then ALTER DATABASE … "
            "REFRESH COLLATION VERSION) — a step the node never takes by itself",
            f"the database's vector extension is 99.0.0 and its library {library}: the extension may name "
            "functions the library running it does not have"]
        # Nothing mended: the catalog says what it said
        with conn.cursor() as cur:
            cur.execute("""SELECT datcollversion, (SELECT extversion FROM pg_extension WHERE extname = 'vector')
                             FROM pg_database WHERE datname = current_database()""")
            assert cur.fetchone() == ("0.1", "99.0.0")
    finally:
        conn.close()
