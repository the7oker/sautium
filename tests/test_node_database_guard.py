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


class _Leftover:
    """A thread that outlived its test, finding no pool and making the
    session's (db_pool._get_pool, under the pool's lock) — a real pool, for
    any other thread that asks meanwhile: opening its connections takes
    until the test sets `made`. The pool's lock says when `comer` came to it."""

    def __init__(self, monkeypatch):
        self.making, self.made, self.came = threading.Event(), threading.Event(), threading.Event()
        self.comer = None
        self.pools = []
        real, lock, leftover = db_pool.psycopg2.pool.ThreadedConnectionPool, db_pool._pool_lock, self

        class Slow(real):
            def __init__(self, *args, **kwargs):
                leftover.making.set()
                leftover.made.wait(10)
                super().__init__(*args, **kwargs)
                leftover.pools.append(self)

        class Watched:
            def acquire(self, timeout=-1):
                if threading.current_thread() is leftover.comer:
                    leftover.came.set()
                return lock.acquire(timeout=timeout)

            def release(self):
                lock.release()

            def __enter__(self):
                self.acquire()

            def __exit__(self, *exc):
                self.release()

        monkeypatch.setattr(db_pool, "_pool", None)
        monkeypatch.setattr(db_pool, "_pool_lock", Watched())
        monkeypatch.setattr(db_pool.psycopg2.pool, "ThreadedConnectionPool", Slow)
        self.thread = threading.Thread(target=self._makes_one, daemon=True)

    @staticmethod
    def _makes_one():
        try:
            db_pool._get_pool()
        except db_pool.psycopg2.OperationalError:
            pass                    # no cluster here: the lock was held and given back all the same

    def meets(self, comer: threading.Thread) -> bool:
        """The leftover in the making, then `comer` started: whether it came
        to the pool's lock while the pool was still being made."""
        self.comer = comer
        self.thread.start()
        assert self.making.wait(10)
        comer.start()
        return self.came.wait(10)

    def end(self, timeout: float = 10) -> None:
        self.made.set()
        self.thread.join(10)
        if self.comer is not None and self.comer.ident is not None:
            self.comer.join(timeout)


@pytest.fixture
def leftover(monkeypatch):
    if db_pool is None:
        pytest.skip("no psycopg2")
    return _Leftover(monkeypatch)


def test_a_pool_a_leftover_thread_is_making_never_replaces_a_tests_own(leftover, monkeypatch):
    """While the leftover makes its pool the next test's fixture puts its
    scratch pool in place: the fixture's swap waits for the pool's lock, so
    its pool is the one that stays."""
    # Closed, as a pool left behind reads: should it outlive this test, the next reader makes its own
    mine = types.SimpleNamespace(closed=True)
    swap = threading.Thread(target=monkeypatch.setattr, args=(db_pool, "_pool", mine), daemon=True)
    try:
        assert leftover.meets(swap), "the swap of the pool did not wait for the pool's lock"
    finally:
        leftover.end(40)
        for pool in leftover.pools:
            pool.closeall()
    assert db_pool._pool is mine


def test_a_close_of_the_pool_waits_for_one_a_leftover_thread_is_making_and_closes_it(leftover, monkeypatch):
    """A fixture that binds the pool by the settings and a close
    (db_pool.close_pool) while the leftover makes its pool from the settings
    as they were — the peer surface's contact log flushing after the file
    that served it: the close waits for the pool's lock and closes that pool
    too, so the next one is made from the fixture's settings
    (test_invite_acceptance_db read the session's database, `relation
    "friends" does not exist`, in a block of files, 2026-12-13)."""
    monkeypatch.setattr(db_pool, "_lane_pools", {})        # the session's lanes are not this close's
    close = threading.Thread(target=db_pool.close_pool, daemon=True)
    try:
        assert leftover.meets(close), "the close of the pool did not wait for the pool's lock"
        assert close.is_alive()                     # held there while the pool is made
    finally:
        leftover.end()
    assert not close.is_alive()
    assert db_pool._pool is None and all(pool.closed for pool in leftover.pools)


def test_the_peer_surfaces_contact_log_writes_only_while_a_server_serves_it(monkeypatch):
    """The writer that flushes the Docker surface's contact log through the
    pool is the app's lifespan's (p2p_app._serving): started with a server,
    ended — its last rows written — at the server's stop, before the node's
    pool closes. A request no server serves, or one cut short past the stop,
    records and starts nothing: a writer a request started flushed every
    5 s past its file, and made the pool on the session's database."""
    TestClient = pytest.importorskip("fastapi.testclient").TestClient
    import p2p_app
    said = []
    monkeypatch.setattr(p2p_app, "_log", types.SimpleNamespace(
        start=lambda: said.append("start"), stop=lambda: said.append("stop"),
        record=lambda **row: said.append(row["endpoint"])))
    with TestClient(p2p_app.app) as served:
        served.get("/nowhere")
    TestClient(p2p_app.app).get("/nowhere")
    assert said == ["start", "other", "stop", "other"]
