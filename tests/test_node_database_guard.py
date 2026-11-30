"""Nothing in the suite reaches the node's own database (tests/conftest.py):
a pool made from the configured settings — what a module reading the
database at import gets, or a timer that outlives its test once the test's
scratch pool is gone — opens the session's own database. Nor this machine's
HQPlayer folder: its settings and its log are the run's own, empty."""

import os
import sys
import threading
import types
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from conftest import HQPLAYER_DIR, SESSION_DATABASE  # noqa: E402

try:
    import db_pool  # noqa: E402
except ImportError:                 # no psycopg2 here: the pool's tests skip themselves
    db_pool = None


def test_a_pool_made_from_the_settings_opens_the_sessions_database(monkeypatch):
    psycopg2 = pytest.importorskip("psycopg2")
    from config import settings
    assert settings.postgres_db == SESSION_DATABASE

    monkeypatch.setattr(db_pool, "_pool", None)
    try:
        row = db_pool.db_query_one("SELECT current_database() AS db")
    except psycopg2.OperationalError as e:
        pytest.skip(f"no PostgreSQL at the configured host: {e}")
    db_pool._pool.closeall()
    assert row["db"] == SESSION_DATABASE


def test_hqplayers_folder_is_the_runs_own_and_empty():
    # hqp_library.local_engine reads HQPlayer's settings from this folder too
    from config import settings
    from playback import hqp_diagnostics
    assert settings.hqplayer_data_dir == HQPLAYER_DIR
    assert hqp_diagnostics.local_log_dir() == Path(HQPLAYER_DIR)
    assert list(Path(HQPLAYER_DIR).iterdir()) == []


def test_uuid_columns_read_as_a_node_reads_them():
    """psycopg2's adapters are the whole process's: one a test file
    registered (register_uuid) changes what every later file of the run reads
    — a node registers none, and reads a uuid column as text."""
    extensions = pytest.importorskip("psycopg2.extensions")
    UUID_OID = 2950
    assert UUID_OID not in extensions.string_types


def test_the_run_has_one_conftest_whichever_name_a_test_imports_it_by():
    """`from tests.conftest import …` and pytest's own `conftest` are one
    module: a second one made a second HQPlayer folder and named it in the
    environment over the first."""
    import conftest
    from tests import conftest as by_package
    assert by_package is conftest
    assert os.environ["HQPLAYER_DATA_DIR"] == HQPLAYER_DIR


def test_a_pool_a_leftover_thread_is_making_never_replaces_a_tests_own(monkeypatch):
    """A thread that outlived its test finds no pool and makes the session's
    (db_pool._get_pool, under the pool's lock) while the next test's fixture
    puts its scratch pool in place: the fixture's swap waits for that lock,
    so its pool is the one that stays."""
    if db_pool is None:
        pytest.skip("no psycopg2")
    making, made, at_the_lock = threading.Event(), threading.Event(), threading.Event()
    real = db_pool.psycopg2.pool.ThreadedConnectionPool
    pools = []

    class Slow(real):
        """The pool the leftover thread makes — a real one, for any other
        thread that asks meanwhile: opening its connections takes until the
        test says."""
        def __init__(self, *args, **kwargs):
            making.set()
            made.wait(10)
            super().__init__(*args, **kwargs)
            pools.append(self)

    class Watched:
        """The pool's lock, saying when the swap came to it."""
        def __init__(self, lock):
            self.lock = lock

        def acquire(self, timeout=-1):
            if threading.current_thread() is swap:
                at_the_lock.set()
            return self.lock.acquire(timeout=timeout)

        def release(self):
            self.lock.release()

        def __enter__(self):
            self.acquire()

        def __exit__(self, *exc):
            self.release()

    def makes_one():
        try:
            db_pool._get_pool()
        except db_pool.psycopg2.OperationalError:
            pass                    # no cluster here: the lock was held and given back all the same

    # Closed, as a pool left behind reads: should it outlive this test, the next reader makes its own
    mine = types.SimpleNamespace(closed=True)
    swap = threading.Thread(target=monkeypatch.setattr, args=(db_pool, "_pool", mine), daemon=True)
    monkeypatch.setattr(db_pool, "_pool", None)
    monkeypatch.setattr(db_pool, "_pool_lock", Watched(db_pool._pool_lock))
    monkeypatch.setattr(db_pool.psycopg2.pool, "ThreadedConnectionPool", Slow)
    leftover = threading.Thread(target=makes_one, daemon=True)
    leftover.start()
    try:
        assert making.wait(10)
        swap.start()
        assert at_the_lock.wait(10), "the swap of the pool did not wait for the pool's lock"
    finally:
        made.set()
        leftover.join(10)
        if swap.ident is not None:
            swap.join(40)
        for pool in pools:
            pool.closeall()
    assert db_pool._pool is mine
