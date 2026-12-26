"""A database connection is waited for, never refused (POOL-QUEUE-1).

psycopg2's pool refuses at once where every connection is in use: twenty
pages behind one locked table made every other request a 500 and /health a
"degraded" node. Now a page waits its turn (db_pool.WaitedPool), and what
plays, what holds a connection already and the node's own threads never stand
in that line.

First the pool itself, on a throwaway database; then the node's app under a
storm; last the code, read: which locks the music shares with a page, how
deep a thread nests its connections, what a peer's request runs on.
"""

import ast
import contextvars
import functools
import sys
import threading
import time
import types
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
BACKEND = REPO / "backend"
for path in (REPO, BACKEND, REPO / "tests"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

psycopg2 = pytest.importorskip("psycopg2")
pytest.importorskip("sqlalchemy")

import psycopg2.pool  # noqa: E402

import db_pool  # noqa: E402
from test_loop_db import _COMMON, _node, _own, node  # noqa: E402,F401

REFUSED = "connection pool exhausted"


# -- the pool ------------------------------------------------------------------

@pytest.fixture
def pool(scratch_dsn, monkeypatch):
    """Two turns for pages, a ceiling of four, one of them the node's own, a
    line of three."""
    monkeypatch.setattr(db_pool, "PAGE_TURNS", 2)
    monkeypatch.setattr(db_pool, "NODES_OWN", 1)
    monkeypatch.setattr(db_pool, "PAGES_WAITING", 3)
    made = db_pool.WaitedPool(1, 4, dsn=scratch_dsn)
    monkeypatch.setattr(db_pool, "_pool", made)
    yield made
    if not made.closed:
        made.closeall()


class _Asker(threading.Thread):
    """One request (a context of its own, `page` or not) or a thread of the
    node's: takes a connection, tells, holds it until let go."""

    def __init__(self, page=True, got=None, name=None):
        super().__init__(daemon=True)
        self.page, self.got, self.label = page, got, name
        self.has, self.let_go = threading.Event(), threading.Event()
        self.error = None
        self.start()

    def run(self):
        contextvars.Context().run(self._ask)

    def _ask(self):
        db_pool.mark_page(self.page)
        self._takes()

    def _takes(self):
        try:
            with db_pool.get_conn():
                if self.got is not None:
                    self.got.append(self.label)
                self.has.set()
                self.let_go.wait(30)
        except psycopg2.Error as e:
            self.error = e
            self.has.set()

    def end(self):
        self.let_go.set()
        self.join(30)
        assert not self.is_alive()


def _until(true, within=10.0):
    end = time.monotonic() + within
    while not true():
        assert time.monotonic() < end
        time.sleep(0.002)


def _holding(pool, n, page=True):
    askers = [_Asker(page) for _ in range(n)]
    for a in askers:
        assert a.has.wait(10) and a.error is None
    return askers


def _at_rest(pool):
    assert not any(pool._out.values()) and not any(pool._lines.values())
    assert not pool._took and not pool._used


def _line(pool, whose="first"):
    return pool._lines[whose]


def test_pages_wait_in_order_and_each_is_given_the_next_connection(pool):
    first = _holding(pool, 2)
    got, waiting = [], []
    for n in range(3):
        waiting.append(_Asker(got=got, name=n))
        _until(lambda: len(_line(pool)) == n + 1)
    assert got == []
    for n, one in enumerate([*first, *waiting[:1]]):
        one.end()
        assert waiting[n].has.wait(10)
        assert got == list(range(n + 1))
    for one in waiting:
        one.end()
        assert one.error is None
    _at_rest(pool)


def test_the_one_past_the_line_is_refused_at_once(pool, caplog):
    held = _holding(pool, 2)
    line = [_Asker() for _ in range(3)]
    _until(lambda: len(_line(pool)) == 3)
    asked = time.monotonic()
    past = _Asker()
    past.join(5)
    assert time.monotonic() - asked < 2 and REFUSED in str(past.error)
    assert isinstance(past.error, psycopg2.pool.PoolError)
    assert "3 requests wait already (2 in use, 2 of them the pages')" in caplog.text
    for one in (*held, *line):
        one.end()
        assert one.error is None
    _at_rest(pool)


def test_who_holds_one_and_the_nodes_own_pass_the_line(pool):
    """One request holds a turn and asks for a second on a thread of its own
    choosing: no turn is asked of it, for others may wait for what it holds."""
    held = _holding(pool, 1)

    def request():
        db_pool.mark_page(True)
        with db_pool.get_conn():
            line = _Asker()
            _until(lambda: len(_line(pool)) == 1)
            second = []

            def asks():
                with db_pool.get_conn() as conn:
                    second.append(conn.closed)
            handed = threading.Thread(target=contextvars.copy_context().run, args=(asks,), daemon=True)
            handed.start()
            handed.join(5)
            assert second == [0] and not line.has.is_set()
            own = _Asker(page=False)
            assert own.has.wait(5) and own.error is None and not line.has.is_set()
            own.end()
            return line

    line = contextvars.Context().run(request)
    assert line.has.wait(5)
    for one in (line, *held):
        one.end()
    _at_rest(pool)


def test_at_the_ceiling_the_nodes_own_come_before_the_pages(pool):
    held = _holding(pool, 1) + _holding(pool, 3, page=False)
    got = []
    page = _Asker(got=got, name="page")
    _until(lambda: len(_line(pool)) == 1)
    own = _Asker(page=False, got=got, name="own")
    _until(lambda: len(_line(pool, "own")) == 1)
    held[1].end()
    assert own.has.wait(5) and got == ["own"]
    held[2].end()
    assert page.has.wait(5) and got == ["own", "page"]
    for one in (page, own, held[0], held[3]):
        one.end()
    _at_rest(pool)


def test_what_pages_hold_beside_their_turns_leaves_the_nodes_own_theirs(pool):
    """A page that holds a session asks for its connection past the line:
    thirty of them behind one locked table had the ceiling to themselves."""
    class Holder(_Asker):
        def _ask(self):
            db_pool.mark_page(True)
            db_pool.holds_one()                 # SQLAlchemy's
            super(Holder, self)._takes()
    got = []
    held = _holding(pool, 1) + [Holder() for _ in range(2)]
    for one in held:
        assert one.has.wait(5)
    turn = _Asker(got=got, name="turn")
    _until(lambda: len(_line(pool)) == 1)
    more = Holder(got=got, name="more")
    _until(lambda: len(_line(pool, "more")) == 1)
    own = _Asker(page=False)
    assert own.has.wait(5) and own.error is None and got == []
    own.end()
    assert got == []                            # what the node's own gives back stays theirs
    held[1].end()
    assert more.has.wait(5) and got == ["more"]
    held[2].end()
    assert turn.has.wait(5)
    for one in (held[0], turn, more):
        one.end()
    _at_rest(pool)


def test_a_wait_ends_at_its_bound(pool, monkeypatch, caplog):
    monkeypatch.setattr(db_pool, "WAIT_S", 0.2)
    held = _holding(pool, 2)
    late = _Asker()
    late.join(5)
    assert REFUSED in str(late.error) and "none came back in" in caplog.text
    assert not _line(pool)
    for one in held:
        one.end()
    _at_rest(pool)


def test_two_that_wait_for_each_other_end_it(pool, monkeypatch):
    """Four of the node's own hold a connection each and ask for a second:
    the ceiling is theirs, nobody can give — the bound ends it, and all is
    given back."""
    monkeypatch.setattr(db_pool, "WAIT_S", 0.3)
    together, errors = threading.Barrier(4), []

    def nested():
        try:
            with db_pool.get_conn():
                together.wait(5)
                with db_pool.get_conn():
                    pass
        except psycopg2.pool.PoolError as e:
            errors.append(e)
    threads = [threading.Thread(target=nested, daemon=True) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert errors and not any(t.is_alive() for t in threads)
    _at_rest(pool)


def test_no_turn_is_lost_between_a_wait_that_ends_and_the_turn_that_comes(pool, monkeypatch):
    """Waits about as long as a hold: the turn comes as the wait gives up,
    again and again; whoever was given it has a connection."""
    monkeypatch.setattr(db_pool, "WAIT_S", 0.003)
    monkeypatch.setattr(db_pool, "PAGES_WAITING", 100)
    served, refused = [], []

    def ask(n):
        def one():
            db_pool.mark_page(n % 3 > 0)
            try:
                with db_pool.get_conn() as conn, conn.cursor() as cur:
                    cur.execute("SELECT 1")
                    time.sleep(0.003)
                    if n % 5 == 0:
                        with db_pool.get_conn():
                            pass
                served.append(n)
            except psycopg2.pool.PoolError:
                refused.append(n)
        contextvars.Context().run(one)
    with ThreadPoolExecutor(12) as askers:
        list(askers.map(ask, range(600)))
    assert len(served) + len(refused) == 600 and served and refused
    _at_rest(pool)


def test_a_connect_refused_gives_its_turn_back(monkeypatch):
    monkeypatch.setattr(db_pool, "PAGE_TURNS", 1)
    monkeypatch.setattr(db_pool, "NODES_OWN", 1)
    away = db_pool.WaitedPool(0, 2, dsn="host=127.0.0.1 port=1 dbname=none connect_timeout=2")
    monkeypatch.setattr(db_pool, "_pool", away)
    for page in (True, True, False, True):
        one = _Asker(page)
        one.join(10)
        assert isinstance(one.error, psycopg2.OperationalError) and not isinstance(one.error, psycopg2.pool.PoolError)
    _at_rest(away)


def test_a_database_that_restarts_ends_nobodys_wait(pool):
    """The holders' connections are cut under them: each comes back broken,
    is thrown away, and the next in line opens his."""
    held = _holding(pool, 2)
    line = [_Asker() for _ in range(2)]
    _until(lambda: len(_line(pool)) == 2)
    own = _Asker(page=False)
    assert own.has.wait(5)
    with db_pool.get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND pid <> pg_backend_pid()")
    for one in held:
        one.end()
    for one in line:
        assert one.has.wait(10) and one.error is None
    for one in (*line, own):
        one.end()
    _at_rest(pool)


def _end_the_others(dsn):
    """What a restart does to every connection that stands. Whose it ended,
    by pid: the server's own worker, or the end of the test before, may stand
    among them."""
    with psycopg2.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("SELECT pid, pg_terminate_backend(pid, 5000) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND pid <> pg_backend_pid()")
        return {pid for pid, _ in cur.fetchall()}


@pytest.mark.parametrize("made", ["WaitedPool", "LivePool"])
def test_after_a_restart_the_next_read_answers_not_the_ninth(scratch_dsn, monkeypatch, made):
    """The server ended every resting connection: the reads that met them
    failed one after another, eight of them, with the database long back."""
    pool = getattr(db_pool, made)(8, 12, dsn=scratch_dsn)
    monkeypatch.setattr(db_pool, "_pool", pool)
    try:
        resting = {c.info.backend_pid for c in pool._pool}
        assert len(resting) == 8 and resting <= _end_the_others(scratch_dsn)
        assert db_pool.db_query_one("SELECT 1 AS n") == {"n": 1}
        assert len(pool._pool) == 1             # the one just made; the dead are gone
        assert db_pool.db_query_one("SELECT 2 AS n") == {"n": 2} and len(pool._pool) == 1
    finally:
        pool.closeall()


def test_with_one_lost_in_use_those_that_rest_go(scratch_dsn, monkeypatch):
    """A server gone with no word on the sockets: the statement that finds
    out is its caller's to repeat or not — it may have been done —, and the
    next one does not find out again."""
    pool = db_pool.WaitedPool(4, 6, dsn=scratch_dsn)
    monkeypatch.setattr(db_pool, "_pool", pool)
    monkeypatch.setattr(db_pool, "_ended", lambda conn: False)
    try:
        _end_the_others(scratch_dsn)
        with pytest.raises(psycopg2.OperationalError):
            db_pool.db_query("SELECT 1")
        assert pool._pool == [] and db_pool.db_query_one("SELECT 1 AS n") == {"n": 1}
        _at_rest(pool)
    finally:
        pool.closeall()


def test_a_closed_pool_says_it_is_closed_and_blames_no_server(scratch_dsn, caplog):
    pool = db_pool.LivePool(2, 4, dsn=scratch_dsn)
    out = pool.getconn()
    pool.closeall()
    with caplog.at_level("INFO"):
        for late in (pool.getconn, lambda: pool.putconn(out)):
            with pytest.raises(psycopg2.pool.PoolError, match="closed"):
                late()
    assert caplog.records == []


def test_sqlalchemys_pool_gives_out_no_dead_one_either(scratch_dsn):
    import database
    from sqlalchemy import text
    assert database.engine.pool._pre_ping
    engine = database.make_engine(scratch_dsn, pool_pre_ping=True, pool_size=4)
    connections = [engine.connect() for _ in range(4)]
    resting = {c.connection.dbapi_connection.info.backend_pid for c in connections}
    for c in connections:
        c.close()
    assert len(resting) == 4 and resting <= _end_the_others(scratch_dsn)
    for _ in range(2):
        with engine.connect() as c:
            assert c.execute(text("SELECT 1")).scalar() == 1
    engine.dispose()


@pytest.mark.parametrize("closed", [False, True])
def test_a_stop_lets_the_line_go(pool, closed):
    held = _holding(pool, 2) + _holding(pool, 2, page=False)
    line = [_Asker(), _Asker(), _Asker(page=False)]
    _until(lambda: len(_line(pool)) == 2 and len(_line(pool, "own")) == 1)
    if closed:
        db_pool.close_pool()
    else:
        db_pool.end_waits()
    for one in line:
        one.join(5)
        assert not one.is_alive() and REFUSED in str(one.error)
    if not closed:
        late = _Asker()                         # nobody new waits
        late.join(5)
        assert REFUSED in str(late.error)
        held[0].end()
        assert _holding(pool, 1)[0].end() is None      # what is free is given still
    for one in held:
        one.end()
    _at_rest(pool) if not closed else None


def test_a_stop_lets_sqlalchemys_line_go(scratch_dsn, monkeypatch):
    """B-642: who waited in the engine's own queue waited out its 30 s."""
    from sqlalchemy.exc import TimeoutError as Refused

    import database
    engine = database.make_engine(scratch_dsn, pool_size=1, max_overflow=1, pool_timeout=db_pool.WAIT_S)
    monkeypatch.setattr(database, "engine", engine)
    held, errors = [engine.connect(), engine.connect()], []

    def asks():
        try:
            engine.connect().close()
        except Refused as e:
            errors.append(e)
    waiters = [threading.Thread(target=asks) for _ in range(3)]
    for one in waiters:
        one.start()
    _until(lambda: len(engine.pool._pool.not_empty._waiters) == 3)
    database.end_waits()
    for one in waiters:
        one.join(5)
        assert not one.is_alive()
    asks()                                          # nobody new waits
    assert len(errors) == 4
    held.pop().close()
    engine.connect().close()                        # what is free is given still
    held.pop().close()
    assert engine.pool.checkedout() == 0
    engine.dispose()


def test_a_new_pool_after_a_close_waits_again(pool, scratch_dsn, monkeypatch):
    from urllib.parse import urlsplit

    from config import settings
    url = urlsplit(scratch_dsn)
    for key, value in dict(postgres_host=url.hostname, postgres_port=url.port, postgres_user=url.username,
                           postgres_password=url.password, postgres_db=url.path.lstrip("/")).items():
        monkeypatch.setattr(settings, key, value)
    db_pool.close_pool()
    held = _holding(None, 2)
    line = _Asker()
    _until(lambda: len(_line(db_pool._pool)) == 1)
    held[0].end()
    assert line.has.wait(5) and line.error is None
    for one in (line, held[1]):
        one.end()
    _at_rest(db_pool._pool)
    db_pool.close_pool()


# -- a request, on whatever threads --------------------------------------------

def test_a_session_opened_on_one_thread_and_closed_on_another_is_counted_once(pool, scratch_dsn, monkeypatch):
    """A `yield` dependency's session is opened, used and closed on whichever
    threads are free. A count a thread keeps would stay at one on the first
    for ever, and every request that ran there after passed the line."""
    import asyncio

    import httpx
    from fastapi import Depends, FastAPI
    from sqlalchemy import event, text
    from sqlalchemy.orm import sessionmaker

    import database
    engine = database.make_engine(scratch_dsn, pool_size=3, max_overflow=0)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine))
    pages, moved = [], []
    event.listen(engine, "checkout", lambda conn, record, proxy: record.info.update(on=threading.get_ident()))
    event.listen(engine, "checkin", lambda conn, record: moved.append(record.info["on"] != threading.get_ident()))

    class Recorded(db_pool._Page):
        def __init__(self):
            super().__init__()
            pages.append(self)
    monkeypatch.setattr(db_pool, "_Page", Recorded)
    monkeypatch.setattr(db_pool, "PAGES_WAITING", 100)
    app = FastAPI()
    inside = []

    def session():
        db = database.SessionLocal()
        try:
            yield db
        finally:
            db.close()

    @app.get("/kept")
    def kept(db=Depends(session)):
        db.execute(text("SELECT 1"))
        inside.append(len(db_pool._page.get().holds))
        with db_pool.get_conn():
            inside.append(len(db_pool._page.get().holds))
        return {}

    async def storm():
        transport = httpx.ASGITransport(app=db_pool.Pages(app))
        async with httpx.AsyncClient(transport=transport, base_url="http://node") as client:
            return await asyncio.gather(*(client.get("/kept") for _ in range(120)))
    answers = asyncio.run(storm())
    assert {a.status_code for a in answers} == {200} and any(moved)
    assert set(inside) == {1, 2} and len(pages) == 120
    assert [p.holds for p in pages] == [[]] * 120
    _at_rest(pool)
    assert engine.pool.checkedout() == 0
    engine.dispose()


def test_a_session_whose_connection_broke_is_counted_back(pool, scratch_dsn):
    from sqlalchemy import text

    import database
    engine = database.make_engine(scratch_dsn, pool_size=1, max_overflow=0, pool_pre_ping=True)

    def request():
        db_pool.mark_page(True)
        page = db_pool._page.get()
        with engine.connect() as conn:
            assert len(page.holds) == 1
            pid = conn.execute(text("SELECT pg_backend_pid()")).scalar()
        assert page.holds == []
        with db_pool.get_conn() as other, other.cursor() as cur:
            cur.execute("SELECT pg_terminate_backend(%s)", (pid,))
        with engine.connect() as conn:                 # the ping finds it dead: made again
            assert conn.execute(text("SELECT pg_backend_pid()")).scalar() != pid
            assert len(page.holds) == 1
            with db_pool.get_conn() as other, other.cursor() as cur:
                cur.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                            "WHERE datname = current_database() AND pid <> pg_backend_pid()")
            with pytest.raises(Exception, match="terminating|closed"):
                conn.execute(text("SELECT 1"))
        assert page.holds == []
    contextvars.Context().run(request)
    engine.dispose()


def test_the_mark_is_each_requests_own():
    """uvicorn makes a kept-alive connection's next request inside the
    context of the one before it."""
    import asyncio
    seen = []

    async def app(scope, receive, send):
        seen.append(db_pool._page.get())

    async def one_connection():
        for path in ("/api/albums/x", "/api/player/pause", "/api/player/media/file/1", "/api/playerless",
                     "/api/albums/x"):
            await db_pool.Pages(app)({"type": "http", "path": path}, None, None)
    asyncio.run(one_connection())
    assert [p is not None for p in seen] == [True, False, False, True, True]
    assert len({id(p) for p in seen if p is not None}) == 3


# -- a lock the music takes too ------------------------------------------------

def test_a_page_that_holds_a_lock_of_the_musics_asks_outside_the_line(pool):
    held = _holding(pool, 2)
    lock = db_pool.AheadLock(threading.RLock())

    def request():
        db_pool.mark_page(True)
        with lock:
            with lock:
                with db_pool.get_conn():
                    pass
            with db_pool.get_conn():                    # still under the outer one
                pass
        assert db_pool._ahead.get() is None
    page = threading.Thread(target=contextvars.Context().run, args=(request,), daemon=True)
    page.start()
    page.join(5)
    assert not page.is_alive()
    late = _Asker()                                     # let go of: the line again
    _until(lambda: len(_line(pool)) == 1)
    for one in held:
        one.end()
    assert late.has.wait(5)
    late.end()
    _at_rest(pool)


def test_a_lock_not_got_changes_nothing():
    lock = db_pool.AheadLock(threading.Lock())
    with lock:
        tried = []
        other = threading.Thread(target=lambda: tried.extend(
            [lock.acquire(blocking=False), lock.acquire(timeout=0.01), db_pool._ahead.get()]))
        other.start()
        other.join(5)
        assert tried == [False, False, None] and db_pool._ahead.get() is True
    assert db_pool._ahead.get() is None


def test_a_sign_out_waits_for_no_act_that_waits_for_a_connection(pool, monkeypatch):
    """"All other devices" ends a device that keeps every turn busy: its acts
    hold the grant's lock over their write, and stood in line with it."""
    import asyncio

    import device_auth
    monkeypatch.setattr(device_auth, "_signed_grant", lambda *_: (1, "a"))
    monkeypatch.setattr(device_auth, "_next_epoch", lambda: 2)
    monkeypatch.setattr(device_auth, "_grant_changed", lambda: None)
    held = _holding(pool, 2)
    done = []

    def act():
        db_pool.mark_page(True)
        device_auth.act_under(b"s" * 32, b"x", lambda: done.append(db_pool.db_query_one("SELECT 1 AS n")["n"]))
    contextvars.Context().run(act)              # every turn held: the act passes the line
    assert done == [1]
    held += _holding(pool, 2, page=False)       # and at the ceiling it is refused at once
    began = time.monotonic()
    with pytest.raises(psycopg2.pool.PoolError):
        contextvars.Context().run(act)
    with device_auth._grant_lock, db_pool.AheadLock(threading.Lock()), pytest.raises(psycopg2.pool.PoolError):
        db_pool.db_query("SELECT 1")            # nor under another lock inside it
    asyncio.run(db_pool.in_grant_lane(device_auth.sign_out_others, b"s" * 32, b"x"))
    assert time.monotonic() - began < 5 and done == [1]
    for one in held:
        one.end()
    _at_rest(pool)


def test_the_queues_lock_is_not_held_over_the_read_of_its_files_lengths(monkeypatch):
    from playback import queue as queue_mod
    item = queue_mod.QueueItem(track_id="t", media_file_id=7, source={"kind": "track"}, title="T", artist="A",
                               duration_seconds=3.0)
    q = queue_mod.CanonicalQueue()
    q.replace([item])

    def rows(_sql, params):
        looked = []
        look = threading.Thread(target=lambda: looked.append(q.snapshot()), daemon=True)
        look.start()
        look.join(5)
        assert looked == [[item]] and params == {"ids": [7]}
        return [{"id": 7, "duration_seconds": 211}]
    monkeypatch.setattr(queue_mod, "_db_query", rows)
    read = q.read_ways_in(lambda it: True, lambda items: [{"kind": "file", "path": "/x.flac", "media_file_id": 7}])
    changed, _owed, raced = q.reread(read)
    assert (changed, raced, item.play["kind"], item.duration_seconds) == ([item], [], "file", 211.0)


def test_the_folders_are_read_outside_their_lock(monkeypatch):
    import library_root
    monkeypatch.setattr(library_root, "_rows", None)
    reading, go = threading.Event(), threading.Event()
    answers = [[{"id": 1, "path": "/old", "label": None}], [{"id": 1, "path": "/new", "label": None}]]

    def slow(*_):
        rows = answers.pop(0)
        reading.set()
        if rows[0]["path"] == "/old":
            assert go.wait(5)
        return rows
    monkeypatch.setattr(library_root, "db_query", slow)
    page = threading.Thread(target=library_root.given, daemon=True)
    page.start()
    assert reading.wait(5)
    assert library_root._rows_lock.acquire(timeout=2)   # nobody waits behind the read
    library_root._rows_lock.release()
    library_root.invalidate()                           # the table written meanwhile
    go.set()
    page.join(5)
    assert library_root._rows is None                   # what was read before it is not kept
    assert [r["path"] for r in library_root._rows or slow()] == ["/new"]


# -- the node's app under a storm ----------------------------------------------

def test_forty_pages_behind_a_lock_all_answer_and_the_player_at_once(node, scratch_dsn):  # noqa: F811
    """Every turn held behind a locked table and as many in line: the player
    and /health answer meanwhile, and nobody is refused."""
    for path in ("/api/chat/sessions", "/api/player/status", "/health"):
        assert node(path, 120.0).status_code == 200
    holder = psycopg2.connect(scratch_dsn)
    n = db_pool.PAGE_TURNS + 24
    try:
        with holder.cursor() as cur, ThreadPoolExecutor(n) as browsers:
            cur.execute("LOCK TABLE chat_sessions IN ACCESS EXCLUSIVE MODE")
            pages = [browsers.submit(node, "/api/chat/sessions", 120.0) for _ in range(n)]
            try:
                _until(lambda: len(_line(db_pool._pool)) == 24, 60)
                assert db_pool._pool._out == {"own": 0, "more": 0, "first": db_pool.PAGE_TURNS}
                asked = time.monotonic()
                for _ in range(3):
                    assert node("/api/player/status").status_code == 200
                    health = node("/health")
                    assert health.status_code == 200 and health.json()["status"] == "healthy"
                assert time.monotonic() - asked < 10 and len(_line(db_pool._pool)) == 24
            finally:
                holder.rollback()
            assert {p.result().status_code for p in pages} == {200}
    finally:
        holder.close()


def test_health_says_degraded_where_the_database_does_not_answer(monkeypatch):
    pytest.importorskip("torch")
    import asyncio

    from config import settings
    monkeypatch.chdir(BACKEND)
    import main
    db_pool.close_pool()
    monkeypatch.setattr(settings, "postgres_host", "127.0.0.1")
    monkeypatch.setattr(settings, "postgres_port", 1)
    said = asyncio.run(main.health_check())
    assert said["status"] == "degraded" and said["checks"]["database"].startswith("error")
    db_pool.close_pool()


def test_beside_everyone_who_waits_the_player_has_its_forty_threads():
    """The thread a request waits on is never the last one."""
    import asyncio

    import anyio.to_thread

    async def look():
        db_pool.room_to_wait()
        loop = asyncio.get_running_loop()
        return anyio.to_thread.current_default_thread_limiter().total_tokens, loop._default_executor._max_workers
    assert asyncio.run(look()) == (db_pool.WEB_THREADS, db_pool.WEB_THREADS)
    assert db_pool.WEB_THREADS - db_pool.PAGE_TURNS - db_pool.PAGES_WAITING == 40
    # a second connection for every page that holds a turn, and the node's own
    assert db_pool.MAX_CONNECTIONS >= 2 * db_pool.PAGE_TURNS + db_pool.NODES_OWN


def test_the_node_makes_room_as_it_starts_and_lets_the_line_go_as_it_stops():
    [lifespan] = [f for f in _node().functions if f.at == ("backend/main.py", "lifespan")]
    calls = [_last(n.func) for n in _own(lifespan.node) if isinstance(n, ast.Call)]
    lines = {_last(n.func): n.lineno for n in _own(lifespan.node) if isinstance(n, ast.Call)}
    served = next(n.lineno for n in _own(lifespan.node) if isinstance(n, ast.Yield))
    assert calls.count("room_to_wait") == 1 and lines["room_to_wait"] < served
    stops = sorted((n for n in _own(lifespan.node) if isinstance(n, ast.Call) and n.lineno > served),
                   key=lambda n: n.lineno)
    assert [ast.unparse(n) for n in stops[:2]] == ["end_waits()", "database.end_waits()"]


def test_strangers_are_heard_while_the_owners_line_is_full_and_take_nothing_of_it(node, monkeypatch):  # noqa: F811
    """Every connection of the owner's pool in use and pages in line: both
    gates before a stranger's request read their tables all the same."""
    import asyncio
    import contextlib

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    import birth_authority
    import p2p_app
    import p2p_identity
    from desktop.p2p import identity_registry
    from routers import peer_chat
    ours = Ed25519PrivateKey.generate()
    monkeypatch.setattr(p2p_identity, "load_signing_key", lambda settings: ours)
    monkeypatch.setattr(p2p_identity, "resolve_identity",
                        lambda settings: {"public_key_hex": ours.public_key().public_bytes_raw().hex()})
    monkeypatch.setattr(birth_authority, "verify_certificate", lambda cert: True)
    monkeypatch.setattr(identity_registry, "observe",
                        lambda conn, cert, **_: {"status": "verified", "anomaly": False})
    monkeypatch.setattr(peer_chat, "_gate", None)
    monkeypatch.setattr(p2p_app, "_gate_svc", None)
    key = "ab" * 32
    with contextlib.ExitStack() as all_held:
        for _ in range(db_pool.MAX_CONNECTIONS):
            all_held.enter_context(db_pool.get_conn())
        page = _Asker()
        _until(lambda: len(_line(db_pool._pool)) == 1)

        async def stranger():
            admitted = await asyncio.wait_for(peer_chat._identity_gate().admit(key, {"pubkey": key}, None, None), 10)
            gate = p2p_app._gate()
            await asyncio.wait_for(gate._in_thread(gate._pool, lambda conn: conn.cursor().execute("SELECT 1")), 10)
            return admitted.status
        assert asyncio.run(stranger()) == "verified"
        assert sum(db_pool._pool._out.values()) == db_pool.MAX_CONNECTIONS and len(_line(db_pool._pool)) == 1
    page.end()
    assert page.error is None
    monkeypatch.setattr(peer_chat, "_gate", None)
    monkeypatch.setattr(p2p_app, "_gate_svc", None)


# -- what forty threads bounded by the way ---------------------------------------

def test_a_searchs_encodes_are_two_to_four_at_once_by_the_cores():
    import discovery_engine
    from desktop.machine_tier import usable_cores
    places = max(2, min(4, usable_cores() // 2))
    seen = []
    discovery_engine._bounded(lambda words: seen.append(discovery_engine._encodes._value))("rain")
    assert seen == [places - 1] and discovery_engine._encodes._value == places
    for encode in ("_encode_bge", "_encode_clap", "_encode_lyrics", "_to_english"):
        assert hasattr(getattr(discovery_engine, encode), "__wrapped__"), encode


def test_a_picture_is_made_on_the_covers_lane():
    """Uploaded or read: as many at once as the lane has threads."""
    code = _node()
    for path, name in (("backend/routers/profile.py", "upload_avatar"), ("backend/routers/artists.py", "set_photo")):
        [route] = [f for f in code.functions if f.at == (path, name)]
        handed = {ast.unparse(n.args[0]): _last(n.func) for n in _own(route.node)
                  if isinstance(n, ast.Call) and _last(n.func) in ("in_looks_lane", "run_in_threadpool", "to_thread")}
        assert handed["keep"] == "in_looks_lane"


def test_a_server_that_takes_fewer_connections_is_said_at_the_start(scratch_dsn, monkeypatch, caplog):
    import db_migrate
    with psycopg2.connect(scratch_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT current_setting('max_connections')::int")
            takes = cur.fetchone()[0]
        monkeypatch.setattr(db_migrate.db_init, "MAX_CONNECTIONS", takes)
        db_migrate._say_connections(conn)
        assert not caplog.records
        monkeypatch.setattr(db_migrate.db_init, "MAX_CONNECTIONS", takes + 1)
        db_migrate._say_connections(conn)
    assert f"start it with max_connections = {takes + 1}" in caplog.text


# -- the DLNA output's one read ------------------------------------------------

@pytest.mark.parametrize("trouble", [psycopg2.pool.PoolError(REFUSED), psycopg2.OperationalError("away")])
def test_a_renderers_way_with_opus_not_answered_is_not_known(monkeypatch, trouble):
    import routers.settings as settings_routes
    from playback.dlna_backend import DlnaBackend

    def away(key):
        raise trouble
    monkeypatch.setattr(settings_routes, "_read", away)
    dap = types.SimpleNamespace(_renderer={"udn": "uuid:x"}, label="DAP")
    assert DlnaBackend._opus_seeks(dap) is None


# -- the code, read ------------------------------------------------------------

_POOL = {"get_conn", "transaction", "db_query", "db_query_one", "db_execute", "db_query_with_ef_search"}
_ORM = {"get_db_context", "SessionLocal"}
_THEIRS = ("backend/db_pool.py", "backend/database.py")
_HANDED = {"to_thread", "run_in_threadpool", "run_in_executor", "act_as_signer", "partial", "in_grant_lane",
           "in_looks_lane", "in_covers_lane", "in_health_lane"}


def _last(func) -> str:
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""


def _asks(path, n, names) -> bool:
    """Whether `n`, in the module `path`, calls one of `names`, whatever name
    that module imports it under."""
    if not isinstance(n, ast.Call):
        return False
    name = _last(n.func)
    if isinstance(n.func, ast.Name):
        name = _node().names[path].get(name, (None, None))[1] or name
    return name in names


@functools.lru_cache(maxsize=1)
def _asking() -> frozenset:
    """The functions that ask for a connection, themselves or by plain calls."""
    code = _node()
    found = {f.at for f in code.functions
             if f.path not in _THEIRS and any(_asks(f.path, n, _POOL | _ORM) for n in _own(f.node))}
    callers = defaultdict(list)
    for f in code.functions:
        for called, _line in f.calls:
            if not called.is_async and f.path not in _THEIRS:
                callers[called.at].append(f.at)
    todo = deque(found)
    while todo:
        for at in callers[todo.popleft()]:
            if at not in found:
                found.add(at)
                todo.append(at)
    return frozenset(found)


def _reached(starts) -> set:
    """Every function `starts` lead to, by calls and by what they hand to a thread."""
    code = _node()
    seen, todo = set(), list(starts)
    while todo:
        f = todo.pop()
        if f.at in seen:
            continue
        seen.add(f.at)
        todo += [called for called, _line in f.calls]
        for n in _own(f.node):
            if _asks(f.path, n, _HANDED):
                todo += filter(None, (code._called(f, a) for a in n.args if isinstance(a, (ast.Name, ast.Attribute))))
    return seen


def _is_route(f) -> bool:
    return any(isinstance(d, ast.Call) and _last(d.func) in ("get", "post", "put", "patch", "delete")
               for d in f.node.decorator_list)


def _lock_of(f, expr):
    """(file, class or None, name) of the lock a `with` item takes, or None."""
    if not (isinstance(expr, (ast.Name, ast.Attribute)) and "lock" in _last(expr).lower()):
        return None
    if isinstance(expr, ast.Name):
        path, name = _node().names[f.path].get(expr.id, (f.path, expr.id))
        return path, None, name or expr.id
    if isinstance(expr.value, ast.Name):
        if expr.value.id == "self":
            return f.path, f.cls, expr.attr
        module, symbol = _node().names[f.path].get(expr.value.id, (None, None))
        if module and symbol is None:
            return module, None, expr.attr
    return None


def _marked_locks() -> set:
    """The locks the code makes as a AheadLock."""
    found = set()

    def walk(path, node, cls):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Assign) and _asks(path, child.value, {"AheadLock"}):
                [to] = child.targets
                found.add((path, cls if isinstance(to, ast.Attribute) else None, _last(to)))
            walk(path, child, child.name if isinstance(child, ast.ClassDef) else cls)
    for path in sorted(BACKEND.rglob("*.py")):
        walk(path.relative_to(REPO).as_posix(), ast.parse(path.read_text(encoding="utf-8")), None)
    return found


# Taken by both, and nothing that plays waits for it
_NO_MUSIC_WAITS = {
    ("backend/claude_code_runner.py", None, "_turns_lock"): "a title's or a mix's words, asked beside what plays",
    ("backend/codex_runner.py", None, "_snapshots_lock"): "the same, of the other agent",
}
_PEERS_ROUTES = ("backend/p2p_app.py", "backend/routers/sync.py", "backend/routers/peer_chat.py",
                 "backend/routers/peer_diag.py")


def _shared_locks() -> set:
    """The locks a page's request may ask for a connection under and others
    than the pages take as well: what plays, the grant lane, the peers'."""
    code = _node()
    players = ("backend/routers/player.py", "backend/routers/media.py")
    pages = _reached(f for f in code.functions if _is_route(f) and f.path not in (*players, *_PEERS_ROUTES))
    music = _reached(f for f in code.functions if f.path.startswith(("backend/playback/", "backend/streaming/"))
                     or f.path in players and _is_route(f))
    lanes = [code._called(f, n.args[0]) for f in code.functions for n in _own(f.node)
             if _asks(f.path, n, {"in_grant_lane", "in_chat_lane", "in_peer_lane", "on_chat_lane"}) and n.args]
    others = music | _reached(filter(None, lanes))
    asked, taken = set(), set()
    for f in code.functions:
        if f.path in _THEIRS:
            continue
        for n in _own(f.node):
            locks = ({_lock_of(f, i.context_expr) for i in n.items} - {None}) if isinstance(n, ast.With) else ()
            if not locks:
                continue
            if f.at in others:
                taken |= set(locks)
            if f.at in pages:
                inside = types.SimpleNamespace(body=n.body)
                for m in _own(inside):
                    called = code._called(f, m.func) if isinstance(m, ast.Call) else None
                    if _asks(f.path, m, _POOL | _ORM) or called is not None and called.at in _asking():
                        asked |= set(locks)
    return asked & taken


def test_every_lock_a_page_reads_under_and_others_take_lifts_it_out_of_the_line():
    """The music, a sign-out would wait behind such a page, and so in the
    pages' line.
    First see whether the read can leave the lock (library_root.given)."""
    shared, marked = _shared_locks(), _marked_locks()
    assert shared - set(_NO_MUSIC_WAITS) == marked, "make it a db_pool.AheadLock, or say why nobody but pages waits"
    assert set(_NO_MUSIC_WAITS) <= shared


# The canon's mutation lock is held over these, so one thread at a time
_ONE_AT_A_TIME = {"algo_canon", "ai_mutations"}


def _nested(beneath_the_canon: bool) -> dict:
    """{function: how many of the pool's connections it holds at once at
    most}, by plain calls; without what runs `beneath_the_canon`'s lock."""
    code = _node()
    functions = [f for f in code.functions if f.path not in _THEIRS]
    over_yield: dict = {}                       # generators that hold one across their yield

    def holds(f, expr) -> int:
        if _asks(f.path, expr, {"get_conn", "transaction"}):
            return 1
        called = code._called(f, expr.func) if isinstance(expr, ast.Call) else None
        return over_yield.get(called.at, 0) if called is not None else 0

    def steps(f):
        """(connections held, the call made) and (held, None) at a yield"""
        todo = [(n, 0) for n in f.node.body]
        while todo:
            n, held = todo.pop()
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                continue
            if isinstance(n, ast.With):
                for i in n.items:
                    todo.append((i.context_expr, held))
                    held += holds(f, i.context_expr)
                if not beneath_the_canon and any(_asks(f.path, i.context_expr, _ONE_AT_A_TIME) for i in n.items):
                    continue
                todo += [(b, held) for b in n.body]
                continue
            if isinstance(n, (ast.Yield, ast.YieldFrom)):
                yield held, None
            elif isinstance(n, ast.Call):
                yield held, n
            todo += [(c, held) for c in ast.iter_child_nodes(n)]

    for _ in range(3):                          # one such generator inside another
        for f in functions:
            most = max((held for held, call in steps(f) if call is None), default=0)
            if most:
                over_yield[f.at] = most
    made = {f.at: [(held + _asks(f.path, call, _POOL), code._called(f, call.func)) for held, call in steps(f) if call]
            for f in functions}
    deepest = dict.fromkeys(made, 0)
    changed = True
    while changed:
        changed = False
        for at, calls in made.items():
            most = max((held + (deepest.get(called.at, 0) if called is not None and not called.is_async else 0)
                        for held, called in calls), default=0)
            if most > deepest[at]:
                assert most < 6, (at, "holds one more at every round: a function that calls itself with one held")
                deepest[at], changed = most, True
    return deepest


def test_nobody_asks_for_a_third_connection_but_the_canon_one_thread_at_a_time():
    """PAGE_TURNS and MAX_CONNECTIONS are counted for two a request and eight
    of the node's own."""
    assert {at: n for at, n in _nested(False).items() if n > 2} == {}
    assert max(_nested(True).values()) == 3


def test_who_holds_a_session_asks_for_one_of_the_pools_at_a_time():
    """He is let past the pages' turns for it: with every connection pages may
    hold given out, those past the turns' own need no more, and one ends. The
    canon, at a start too, and the scan ask for two, a pass at a time and no
    page."""
    code, deepest = _node(), _nested(False)
    held = {}
    for f in code.functions:
        calls = [n for n in _own(f.node) if isinstance(n, ast.Call)]
        if f.path in _THEIRS or not any(_asks(f.path, n, _ORM) for n in calls):
            continue
        for n in calls:
            called = code._called(f, n.func)
            held[f.at] = max(held.get(f.at, 0), _asks(f.path, n, _POOL),
                             deepest.get(called.at, 0) if called is not None else 0)
    assert len(held) > 40 and {at for at, n in held.items() if n > 1} == {
        ("backend/canon/post_import.py", "run"), ("backend/db_migrate.py", "_name_cards"),
        ("backend/main.py", "_canon_run"), ("backend/main.py", "_scan_round")}


# What a peer's request reaches that runs on no lane of its own, each with a bound
_BESIDE_THE_LANES = {
    ("backend/p2p_app.py", "log.stop"): "the surface's own stop",
    ("desktop/p2p/gate_service.py", "admission.solve"): "a payment's checks, VERIFY_CONCURRENCY at once; no database",
    ("desktop/p2p/identity_registry.py", "identity_proof.verify_proof"): "one evaluation at a time; no database",
    ("desktop/p2p/chat_client.py", "self._write_settings_blocking"): "one word of the node's own address; its own "
                                                                     "connection",
    ("desktop/p2p/similarity.py", "self._run"): "the node's one index, built on a thread of its own",
    ("desktop/p2p/sync_queries.py", "_carry_filters_upkeep"): "the node's one build of its carry filters, a thread "
                                                              "and a connection at a time",
}
_LAUNCHERS = ("desktop/p2p/sync_server.py", "desktop/p2p/p2p_manager.py")


def _peers_functions() -> dict:
    """Every function a peer's request may run: a method no reading can tell
    by its class is taken for each of its name in the peers' modules."""
    code = _node()

    def meant(f, func) -> list:
        called = code._called(f, func)
        if called is not None:
            return [called]
        if not isinstance(func, ast.Attribute) or isinstance(func.value, ast.Name) and func.value.id == "self":
            return []
        if isinstance(func.value, ast.Name) and func.value.id in ("carry_queries", "mb_slice_queries", "lb_slice_queries"):
            return [f for f in code.functions if f.at == (f"desktop/p2p/{_MODULES[func.value.id]}.py", func.attr)]
        return [] if func.attr in {*_COMMON, "drain"} else [
            m for m in code.methods.get(func.attr, ())
            if m.path in _PEERS_ROUTES or m.path.startswith("desktop/p2p/") and m.path not in _LAUNCHERS]

    seen: dict = {}
    todo = [f for f in code.functions if f.path == "backend/p2p_app.py" or f.path in _PEERS_ROUTES and _is_route(f)]
    while todo:
        f = todo.pop()
        if f.at in seen:
            continue
        seen[f.at] = f
        todo += f.inner.values()
        for n in _own(f.node):
            if isinstance(n, ast.Call):
                for given in (n.func, *(a for a in n.args if isinstance(a, (ast.Name, ast.Attribute)))):
                    todo += meant(f, given)
    return seen


# sync.py takes them from a loader (_load_carry)
_MODULES = {"carry_queries": "sync_queries", "mb_slice_queries": "mb_slice_queries", "lb_slice_queries": "lb_slice_queries"}


def test_a_peers_request_runs_on_the_peers_lanes_and_takes_nothing_of_the_owners():
    """A stranger on the internet never stands in the owner's line, never
    holds a turn of his, and never takes one of the threads he waits on."""
    code = _node()
    routes = [f for f in code.functions if f.path in _PEERS_ROUTES and _is_route(f)]
    assert len(routes) > 20
    assert [f.at for f in routes if not f.is_async] == [], "a plain def runs on the Web UI's threads"
    lanes, beside = 0, set()
    functions = _peers_functions()
    for f in functions.values():
        for n in (n for n in _own(f.node) if isinstance(n, ast.Call)):
            lanes += _last(n.func) in ("in_peer_lane", "in_chat_lane")
            if _last(n.func) in ("to_thread", "run_in_threadpool", "run_in_executor", "submit", "Thread"):
                [what, *_] = [k.value for k in n.keywords if k.arg == "target"] or [
                    a for a in n.args if not (isinstance(a, ast.Constant) and a.value is None)]
                if isinstance(what, ast.Lambda):
                    what = next(c.func for c in ast.walk(what.body) if isinstance(c, ast.Call))
                beside.add((f.path, ast.unparse(what)))
    beside.remove(("backend/db_pool.py", "_lane_executors[name]"))      # a lane itself
    assert lanes > 20 and beside == set(_BESIDE_THE_LANES)
    # The gates, asked by name: the identity's stood in the owner's pool, unseen for its method's common name
    assert {("desktop/p2p/identity_registry.py", "IdentityGate.admit"),
            ("desktop/p2p/gate_service.py", "GateService.check_payment")} <= set(functions)


def test_the_backend_gives_every_gate_of_the_peers_a_lane():
    """A gate reads where `in_thread` runs it, by itself the launcher's
    executor: here, a lane."""
    code = _node()
    takes = {cls for path in code.classes for cls, methods in code.classes[path].items()
             if "__init__" in methods and "in_thread" in {a.arg for a in methods["__init__"].node.args.kwonlyargs}}
    assert takes == {"GateService", "IdentityGate"}
    given = [ast.unparse(k.value) for f in code.functions if f.path.startswith("backend/") for n in _own(f.node)
             if isinstance(n, ast.Call) and _last(n.func) in takes
             for k in n.keywords if k.arg == "in_thread"]
    assert sorted(given) == ["in_chat_lane", "in_peer_lane"]
