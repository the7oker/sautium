"""`database.get_db_context` names a failure by what failed (B-313): the
database's own errors — SQLAlchemy's, psycopg2's raised through a raw
cursor — are logged as "Database error"; anything else raised inside the
context (a model fetch that failed under the background loop) propagates
under its own name, never labelled a database fault. Either way the session
is rolled back and closed.

On the module's scratch database (conftest.scratch_dsn), skipped without a
cluster."""

import logging
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")
sqlalchemy = pytest.importorskip("sqlalchemy")


@pytest.fixture
def sessions(scratch_dsn, monkeypatch):
    """get_db_context's sessions on the scratch database."""
    from sqlalchemy.orm import sessionmaker
    import database
    engine = database.make_engine(scratch_dsn)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine))
    yield engine
    engine.dispose()


class ModelFetchFailed(Exception):
    pass


def _labelled(caplog) -> list:
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("Database error")]


def test_an_error_that_is_not_the_databases_propagates_under_its_own_name(sessions, caplog):
    from sqlalchemy import text
    from database import get_db_context
    with caplog.at_level(logging.DEBUG, logger="database"):
        with pytest.raises(ModelFetchFailed):
            with get_db_context() as db:
                db.execute(text("CREATE TEMP TABLE kept (x int)"))
                raise ModelFetchFailed("the text model could not be fetched")
    assert _labelled(caplog) == []
    # what the context did before the failure is rolled back
    with get_db_context() as db:
        assert db.execute(text("SELECT to_regclass('pg_temp.kept')")).scalar() is None


@pytest.mark.parametrize("road", ["the session", "a raw cursor"])
def test_the_databases_own_error_is_said_as_one(sessions, caplog, road):
    from sqlalchemy import text
    from database import get_db_context
    with caplog.at_level(logging.DEBUG, logger="database"):
        with pytest.raises((sqlalchemy.exc.SQLAlchemyError, psycopg2.Error)):
            with get_db_context() as db:
                if road == "the session":
                    db.execute(text("SELECT 1 / 0"))
                else:
                    db.connection().connection.cursor().execute("SELECT 1 / 0")
    assert len(_labelled(caplog)) == 1 and "division by zero" in _labelled(caplog)[0]
