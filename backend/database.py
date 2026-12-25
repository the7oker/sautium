"""
Database connection and session management.
"""

import logging
from contextlib import contextmanager
from typing import Generator

import psycopg2
import psycopg2.errors
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.orm import sessionmaker, Session
from sqlalchemy.pool import QueuePool, StaticPool
from sqlalchemy.util import queue as sqla_queue

from config import settings
from db_pool import WAIT_S, holds_one, lets_go
from sql_queries import SearchTooLong

logger = logging.getLogger(__name__)


class _Line(sqla_queue.Queue):
    """Where SQLAlchemy's pool keeps its connections at rest, and who finds
    none waits: told of the node's stop, it keeps nobody."""

    shut = False

    def _empty(self) -> bool:
        empty = super()._empty()
        if empty and self.shut:
            raise sqla_queue.Empty          # the wait's own end, before its time
        return empty

    def end_waits(self) -> None:
        with self.mutex:
            self.shut = True
            self.not_empty.notify_all()


class LinePool(QueuePool):
    _queue_class = _Line

    def end_waits(self) -> None:
        """db_pool.end_waits, of this pool: who waits is refused now, who asks
        later gets what is free at once or is refused."""
        self._pool.end_waits()


def make_engine(dsn: str, **kwargs) -> Engine:
    """An engine over a libpq DSN — settings.database_url, which psycopg2 and
    pg_dump take as it is. The driver is named because the default moved
    under us: SQLAlchemy 2.1 maps a bare postgresql:// to psycopg 3, which no
    node installs (requirements carry psycopg2, and every raw connection here
    is psycopg2), so a fresh install died importing it (2026-10-05).

    An error never prints a statement's parameters: it lands in the log, the
    log in a support bundle, and what is stored stays on this node (the video a
    track was heard from, WRONG-REC-1).

    A connection given out is told to db_pool, whose line lets a request past
    that holds one already, of either pool; its record remembers whom it was
    counted to, for a session may be closed on another thread than it was
    opened on."""
    engine = create_engine(make_url(dsn).set(drivername="postgresql+psycopg2"),
                           hide_parameters=True, poolclass=LinePool, **kwargs)

    @event.listens_for(engine, "checkout")
    def _given_out(connection, record, proxy):
        record.info["holds"] = holds_one()

    @event.listens_for(engine, "checkin")
    def _came_back(connection, record):
        lets_go(record.info.pop("holds", None))

    return engine


engine = make_engine(
    settings.database_url,
    echo=settings.sautium_sql_echo,
    pool_pre_ping=True,  # Verify connections before using
    pool_size=10,
    max_overflow=20,
    pool_timeout=WAIT_S
)


def end_waits() -> None:
    engine.pool.end_waits()


# Create session factory
SessionLocal = sessionmaker(
    autocommit=False,
    autoflush=False,
    bind=engine
)


def session_on(conn) -> Session:
    """A session over an open psycopg2 connection, on its transaction: what
    the canon's merges (written against a Session) do lands beside what the
    caller's cursors did, and commits or rolls back with it. The caller
    commits the connection — a session that never executed holds none, and
    its commit commits nothing — and closes the session after (its close
    rolls the connection back). The pool never resets or closes the
    connection, which stays the caller's; the global engine's dialect is
    borrowed, so no first-connect probe (and its rollback) runs on it."""
    pool = StaticPool(lambda: conn, reset_on_return=None)
    return Session(bind=Engine(pool, engine.dialect, engine.url), autoflush=False)


@contextmanager
def get_db_context() -> Generator[Session, None, None]:
    """
    Get database session as context manager.
    Usage:
        with get_db_context() as db:
            ...
    """
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except (SQLAlchemyError, psycopg2.Error) as e:
        db.rollback()
        logger.error("Database error: %s", e)
        raise
    except Exception:
        # Not the database's: it goes on under its own name — a model fetch
        # that failed inside a pass read as a database fault (B-313)
        db.rollback()
        raise
    finally:
        db.close()


# What the assistant's own login has (desktop/db_init), so that a search ends
# for a person and for every model at the same moment
SEARCH_LIMIT = "30s"


@contextmanager
def search_session() -> Generator[Session, None, None]:
    """A session for a search of the catalogue: a statement of it that runs
    over SEARCH_LIMIT is ended by the database itself, whoever has stopped
    waiting for it, and is SearchTooLong here."""
    with get_db_context() as db:
        db.execute(text("SELECT set_config('statement_timeout', :limit, true)"), {"limit": SEARCH_LIMIT})
        try:
            yield db
        except OperationalError as e:
            if not isinstance(e.orig, psycopg2.errors.QueryCanceled):
                raise
            logger.warning("A search was ended by the database: %s", str(e.orig).strip())
            raise SearchTooLong from e


def search_query(sql: str, params=None) -> list[dict]:
    """db_pool.db_query for a search (assistant_queries.search_tracks)."""
    with search_session() as db:
        return [dict(row) for row in db.connection().exec_driver_sql(sql, params).mappings()]


def init_db():
    """Initialize database (create tables if needed)."""
    from models import Base
    Base.metadata.create_all(bind=engine)
    logger.info("Database tables created/verified")
