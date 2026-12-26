"""
Thread-safe database connection pool for raw SQL queries.

One shared pool, whose connection is waited for (WaitedPool, since
2026-12-25, POOL-QUEUE-1): psycopg2's own refuses at once where every
connection is in use, and twenty requests behind one locked table made
every other page a 500.

Who stands in line: a request of the Web UI's (Pages marks it), for
the first connection it holds, one of PAGE_TURNS; the next is handed to the
first in line as one comes back. Who never does: a request that holds a
connection already, of this pool or SQLAlchemy's (database.make_engine tells
it) — what it holds may be what the others wait for —, and the node's own
threads, which are not many as requests are: the outputs, the queue, the
listens, the passes, the listeners' handlers. What plays never waits behind
the pages: all they hold, their second connections too, leaves NODES_OWN of
the pool's ceiling, MAX_CONNECTIONS, and at the ceiling the node's own come
first, then who holds one, then the line. Every wait ends in WAIT_S, so two
threads that wait for each other's connections end it too.

The player's routes (/api/player/) are no pages: a pause, a Next, the bytes
of the track a browser plays. Everything else asked over HTTP is, the
assistant's tools with it: an agent may ask for many things at once, and a
person waits for them as he does for a page. The thread that holds an
assistant's turn is the node's own: a turn a session, and its end writes the
reply.

The peer lanes: the peer surface (p2p_app) runs its blocking work — SQL,
parsing, crypto — on threads of its own, and every connection taken on one
of them comes from a pool of its own. Two lanes, because a peer sends two
kinds of traffic: bulk data (inventory, pulls, slices, carry) in
`in_peer_lane`, and the small, waited-on exchanges of chat, relay,
diagnostics and /health's counts in `in_chat_lane`. A flood of either
queues behind its own threads; the other lane, the Web UI's loop and its
pool keep serving.

The grant lane: every change of what the device token derives from — a
sign-out, an identity's rotation, an account written (device_auth's
_grant_lock) — runs on one thread of its own with a pool of its own
(`in_grant_lane`), never on the loop, which would wait there for a bound
act's write, and never in the Web UI's threads or pool, which a device with
a live token can keep full: "All other devices" is the owner's way to end
that device.

The cover lanes (since 2026-12-23, DOORS-1): the cover routes take no
signature (an <img> cannot sign), so nothing here says how many of them run
at once. In `in_covers_lane` what the database answers at once —
a cover by its id, a file's, the photo an artist wears; in `in_looks_lane`
what takes a disk, an encoder or the network — a look for an album's cover,
a photo read or fetched. A page of covers, however long, waits in its own
line, and holds no more of any pool than the lanes have threads: the
player, the tracker and every signed route have the rest, and the threads
they had.

The listen lane: the one writer of finished listens (playback/tracker) keeps
a pool of its own, whatever fills the others — a listen that found every
connection in use was lost.

The health lane (since 2026-12-25): what the Web UI's /health asks, on a
connection of its own, so its "degraded" says the database does not answer
and never that others stand in line.

No pool here gives out a connection the server has ended (LivePool), as
SQLAlchemy's does not (its pre-ping): a database restarted left every resting
one dead, and as many reads failed one after another, long after it was back.

And Listener, the one way a backend module hears NOTIFY: a thread of its
own on a connection of its own, stopped at once.
"""

import asyncio
import atexit
import functools
import logging
import selectors
import socket
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Callable, Iterator, Optional, Sequence

import anyio.to_thread
import psycopg2
import psycopg2.extensions
import psycopg2.extras
import psycopg2.pool

from config import settings
from desktop.machine_tier import usable_cores

logger = logging.getLogger(__name__)
# A LISTEN connection's own loss, or a handler's: the database is away or
# failed the statement (desktop/p2p/sync_walk.LOST_CONNECTION, the asyncio
# side's). A handler on the pool meets one more: no connection within its
# wait, a busy moment, not a bug.
LOST_CONNECTION = (psycopg2.OperationalError, psycopg2.InterfaceError)
NO_ANSWER = LOST_CONNECTION + (psycopg2.pool.PoolError,)

_pool: "Optional[WaitedPool]" = None

# psycopg2 keeps only `minconn` idle connections and CLOSES every other one
# on putconn, so a burst (the Home screen fires nine queries at once) above
# this count opens a fresh server backend per request and pays the whole
# connect each time. Sized for that burst plus the background workers;
# MAX_CONNECTIONS is the ceiling under load.
IDLE_CONNECTIONS = 8
# The pages' turns, each with room for a second connection inside its first
# (/api/settings asks for one), and eight for the node's own threads whatever
# the pages hold. One pass asks for a third, the artists' canon, inside its
# own lock, so once at a time (tests/test_pool_line.py reads the code for
# both): with all the pages may hold given out, somebody of them needs no
# more. Counted with everything else that connects: test_db_connections.
PAGE_TURNS = 16
MAX_CONNECTIONS = 40
NODES_OWN = 8
# The requests that may stand in the pages' line; the next is refused at once
PAGES_WAITING = 100
# The threads of each kind the Web UI's requests run on: FastAPI's, which run a
# plain `def` route and read a file out, and asyncio's, which run what a route
# hands over (to_thread). A request that waits here holds one as long as it
# waits, so beside every page that may hold a turn or stand in line there are
# the forty FastAPI has of its own accord: a pause, a Next, the bytes of the
# track a browser plays. What is heavy and was bounded by those forty alone
# has a bound of its own (discovery_engine, desktop/utils, the looks lane).
WEB_THREADS = 40 + PAGE_TURNS + PAGES_WAITING
# SQLAlchemy's own wait (database.make_engine)
WAIT_S = 30.0

# The lanes' threads; each lane's pool holds two connections per thread —
# a job may take a second inside its first (a helper that opens its own) —
# so a job never waits for a connection, only for a thread. A look for a cover
# reads a disk and encodes a picture: six, a browser's connections to the
# node, where there is a core for each (measured with four on eight cores: a
# page of new covers a quarter slower), four on a small board.
LANES = {"peer": 6, "chat": 4, "grant": 1, "covers": 3, "looks": max(4, min(6, usable_cores())), "listen": 1,
         "health": 1}
# The connections a lane keeps open between its jobs, where not one: a page
# asks for tens of covers in a burst, and a connection past these is closed
# at its return and opened again for the next.
_LANE_IDLE = {"covers": LANES["covers"]}
_lane_pools: dict = {}
_pool_lock = threading.Lock()
_lane = threading.local()


class _Page:
    """A request that stands in the pages' line: a mark for each connection
    it holds, of either pool. The request's own and not a thread's: a
    dependency's session is opened, used and closed on whichever threads are
    free. A list, whose append and pop are one step each."""

    __slots__ = ("holds",)

    def __init__(self) -> None:
        self.holds: list = []


_page: "ContextVar[Optional[_Page]]" = ContextVar("page", default=None)
# Under an AheadLock: whether its holder waits at the ceiling. None without one
_ahead: "ContextVar[Optional[bool]]" = ContextVar("ahead", default=None)


def mark_page(stands_in_line: bool) -> None:
    """What the caller's context asks from here on — its threads and tasks
    too — stands in the pages' line, or does not. Said for every request: a
    connection's next one is born in the context of the one before it."""
    _page.set(_Page() if stands_in_line else None)


class Pages:
    """Pure ASGI: every request of the Web UI's stands in the pages' line for
    its first connection, except the player's own."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http":
            mark_page(not scope["path"].startswith("/api/player/"))
        await self.app(scope, receive, send)


def room_to_wait() -> None:
    """WEB_THREADS of each kind on the running loop, made as they are needed:
    FastAPI's end after ten idle seconds, asyncio's stay."""
    anyio.to_thread.current_default_thread_limiter().total_tokens = WEB_THREADS
    asyncio.get_running_loop().set_default_executor(
        ThreadPoolExecutor(max_workers=WEB_THREADS, thread_name_prefix="asyncio"))


def holds_one() -> "Optional[list]":
    """A connection taken outside this module (SQLAlchemy's) counted to the
    request that took it; what to give `lets_go` when it goes back, on
    whatever thread that happens."""
    page = _page.get()
    if page is None:
        return None
    page.holds.append(True)
    return page.holds


def lets_go(holds: "Optional[list]") -> None:
    if holds is not None:
        holds.pop()


class AheadLock:
    """A lock held across a word with the database that others than the pages
    take, what plays first of all: a page's request that holds it asks for
    its connection as the node's own threads do, else they waited in the
    pages' line behind it. For a read that cannot leave its lock (one that
    can, does: library_root.given). `waits=False`: nor does its holder wait
    at the ceiling — he gets what is free at once or is refused, for who
    waits for the lock must not wait for a connection either
    (device_auth._grant_lock)."""

    def __init__(self, lock, waits: bool = True) -> None:
        self._lock = lock
        self._waits = waits
        self._were: list = []                # the holder's alone, one a hold

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        if not self._lock.acquire(blocking, timeout):
            return False
        before = _ahead.get()
        self._were.append(before)
        _ahead.set(self._waits and before is not False)
        return True

    def release(self) -> None:
        _ahead.set(self._were.pop())
        self._lock.release()

    __enter__ = acquire

    def __exit__(self, *exc) -> None:
        self.release()


class _Turn:
    """One who waits: woken by who gives him his turn, or refuses it."""

    __slots__ = ("woken", "given")

    def __init__(self) -> None:
        self.woken = threading.Event()
        self.given = False


class LivePool(psycopg2.pool.ThreadedConnectionPool):
    """psycopg2's pool, less the connections the server has ended while they
    rested here. Whoever ends one, the server or a kernel for it, leaves its
    word on the socket, so a look at it says so with nothing asked over it:
    some microseconds at each hand-out, where a ping is a round trip. A
    restart ends them all, so with the one found dead all that rest go, and
    so they do where one is lost in use."""

    def _getconn(self, key=None):            # psycopg2's own, under its lock
        if self._pool and not self.closed and _ended(self._pool[-1]):
            self._let_rest_go()
        return super()._getconn(key)

    def _putconn(self, conn, key=None, close=False) -> None:
        if conn.closed and not close and not self.closed:
            self._let_rest_go()
        super()._putconn(conn, key, close)

    def _let_rest_go(self) -> None:
        if self._pool:
            logger.info("%d resting database connection(s) let go: the server ended one", len(self._pool))
        for conn in self._pool:
            conn.close()
        self._pool.clear()


def _ended(conn) -> bool:
    with selectors.DefaultSelector() as sel:
        sel.register(conn.fileno(), selectors.EVENT_READ)
        return bool(sel.select(0))


# Who asks for a connection of the shared pool: a page's request for its first,
# the same for one more, everybody else — and who holds a lock they wait for
_FIRST, _MORE, _OWN = "first", "more", "own"


class WaitedPool(LivePool):
    """The shared pool (the module doc): a turn first, then psycopg2's
    connection, which is there by then. The turn goes back after the
    connection does, to the first who waits and to nobody else, so his is
    the connection just returned and no newcomer takes it before him."""

    def __init__(self, minconn: int, maxconn: int, **connect) -> None:
        self._turns = threading.Lock()
        # Connections given out, or a turn's on its way to one, by whose
        self._out = {_OWN: 0, _MORE: 0, _FIRST: 0}
        self._lines: dict = {who: deque() for who in self._out}      # in the order they are served
        self._shut = False
        self._in_server: set = set()         # the sessions that wait there (waits_in_server): their pids
        self._took: dict = {}                # id(connection) → (whose, the request's holds)
        super().__init__(minconn, maxconn, **connect)

    def getconn(self, key=None):
        page, ahead = _page.get(), _ahead.get()
        who = _OWN if page is None or ahead is not None else _MORE if page.holds else _FIRST
        self._take(who, waits=ahead is not False)
        try:
            conn = super().getconn(key)
        except BaseException:
            self._give(who)
            raise
        self._took[id(conn)] = who, holds_one()
        return conn

    def putconn(self, conn, key=None, close=False) -> None:
        who, holds = self._took.pop(id(conn))
        try:
            super().putconn(conn, key, close)
        finally:
            lets_go(holds)
            self._give(who)

    def closeall(self) -> None:
        self.end_waits()
        super().closeall()

    def end_waits(self) -> None:
        """Nobody waits from here on: who does now is refused, and who asks
        later gets what is free at once or is refused, as psycopg2's pool
        does it; a session that waits in the server is ended. The node is
        stopping, and a wait would hold its stop."""
        with self._turns:
            self._shut = True
            in_server = list(self._in_server)
            waited = [turn for line in self._lines.values() for turn in line]
            for line in self._lines.values():
                line.clear()
        for turn in waited:
            turn.woken.set()
        if in_server:
            # On a thread of its own: the node's loop asks this, and asyncio's
            # threads may all be waiting themselves
            threading.Thread(target=self._end_in_server, args=(in_server,), daemon=True,
                             name="waits-in-server").start()

    def _end_in_server(self, pids: list) -> None:
        """End these sessions. Ended, not cancelled: a cancel that comes
        between two statements is dropped."""
        try:
            conn = psycopg2.connect(*self._args, **self._kwargs)
            try:
                with conn, conn.cursor() as cur:
                    cur.execute("SELECT pg_terminate_backend(pid) FROM unnest(%s) AS pid", (pids,))
            finally:
                conn.close()
        except psycopg2.Error as e:
            logger.warning("the sessions that wait in the server were not ended: %s", str(e).strip())

    @contextmanager
    def waits_in_server(self, conn):
        """For the block, `conn` may wait there for a lock another session
        keeps for hours. The pool's close waits for the statement of every
        connection, and the lock's request would outlive this process."""
        pid = conn.info.backend_pid
        with self._turns:
            if self._shut:
                raise psycopg2.pool.PoolError("the node is stopping")
            self._in_server.add(pid)
        try:
            yield
        finally:
            with self._turns:
                self._in_server.discard(pid)

    def _take(self, who: str, waits: bool) -> None:
        turn = None
        with self._turns:
            line = self._lines[who]
            if not line and self._free(who):
                self._out[who] += 1
                return
            if self._shut:
                why = "the node is stopping"
            elif not waits:
                why = "others wait for what is held here"
            elif who == _FIRST and len(line) >= PAGES_WAITING:
                why = f"{PAGES_WAITING} requests wait already"
            else:
                turn = _Turn()
                line.append(turn)
        if turn is not None:
            turn.woken.wait(WAIT_S)
            with self._turns:
                if turn.given:
                    return
                if turn in line:
                    line.remove(turn)
                    why = f"none came back in {WAIT_S:.0f} s"
                else:
                    why = "the node is stopping"
        logger.warning("no database connection: %s (%d in use, %d of them the pages')",
                       why, sum(self._out.values()), self._out[_FIRST] + self._out[_MORE])
        raise psycopg2.pool.PoolError("connection pool exhausted")

    def _give(self, who: str) -> None:
        with self._turns:
            self._out[who] -= 1
            for whose, line in self._lines.items():
                while line and self._free(whose):
                    turn = line.popleft()
                    self._out[whose] += 1
                    turn.given = True
                    turn.woken.set()

    def _free(self, who: str) -> bool:
        own, more, first = self._out.values()
        return (own + more + first < self.maxconn
                and (who == _OWN or more + first < self.maxconn - NODES_OWN)
                and (who != _FIRST or first < PAGE_TURNS))


# The most ids one statement names in an array literal. PostgreSQL parses
# and plans such an array element by element (a selectivity estimate each),
# about 1.5 kB of the backend's memory per id until the statement ends: a
# 35 000-track library's forget took 70 MB above the backend's own in one
# statement, rising with the library (MEM-BOUND-1). A step that names a
# library's set names it this many at a time; what a part's rows name in
# turn (their credits, their names) is that part's, a few per id.
ID_BATCH = 500


def id_batches(items: Sequence) -> Iterator[list]:
    """`items` in their order, ID_BATCH at a time."""
    for i in range(0, len(items), ID_BATCH):
        yield list(items[i:i + ID_BATCH])


def _lane_executor(name: str) -> ThreadPoolExecutor:
    def mark():
        _lane.name = name
    return ThreadPoolExecutor(max_workers=LANES[name], thread_name_prefix=f"{name}-lane",
                              initializer=mark)


_lane_executors = {name: _lane_executor(name) for name in LANES}


def _get_pool() -> psycopg2.pool.ThreadedConnectionPool:
    global _pool
    lane = getattr(_lane, "name", None)
    with _pool_lock:
        if lane is not None:
            pool = _lane_pools.get(lane)
            if pool is None or pool.closed:
                pool = _lane_pools[lane] = LivePool(
                    minconn=_LANE_IDLE.get(lane, 1), maxconn=2 * LANES[lane],
                    dsn=settings.database_url, options="-c timezone=UTC")
                logger.info("%s-lane connection pool initialized (%d-%d connections)",
                            lane, _LANE_IDLE.get(lane, 1), 2 * LANES[lane])
            return pool
        if _pool is None or _pool.closed:
            _pool = WaitedPool(
                minconn=IDLE_CONNECTIONS,
                maxconn=MAX_CONNECTIONS,
                dsn=settings.database_url,
                options="-c timezone=UTC",
            )
            logger.info("Database connection pool initialized (%d-%d connections)",
                        IDLE_CONNECTIONS, MAX_CONNECTIONS)
        return _pool


def end_waits() -> None:
    """The node begins to stop: the shared pool's line is let go, and nobody
    new stands in it."""
    pool = _pool
    if pool is not None:
        pool.end_waits()


def ends_with_node(conn):
    """WaitedPool.waits_in_server, of the shared pool."""
    return _get_pool().waits_in_server(conn)


def end_session(pid: int) -> None:
    """One session of the shared pool ended in the server, as the node's stop
    ends those that wait there (WaitedPool.end_waits): a person's Cancel."""
    _get_pool()._end_in_server([pid])


def close_pool():
    """Under the pool's lock, as _get_pool makes one: a pool a thread is
    making as the close comes is waited for and closed with the rest, never
    put in place after it — made from the settings it read before the close."""
    global _pool
    with _pool_lock:
        if _pool and not _pool.closed:
            _pool.closeall()
            logger.info("Database connection pool closed")
            _pool = None
        for lane, pool in list(_lane_pools.items()):
            if not pool.closed:
                pool.closeall()
            _lane_pools.pop(lane, None)


atexit.register(close_pool)


async def _in_lane(name: str, fn, args, kwargs):
    return await asyncio.get_running_loop().run_in_executor(
        _lane_executors[name], functools.partial(fn, *args, **kwargs))


async def in_peer_lane(fn, *args, **kwargs):
    """`fn(*args, **kwargs)` on the bulk peer lane — a peer's data requests."""
    return await _in_lane("peer", fn, args, kwargs)


async def in_chat_lane(fn, *args, **kwargs):
    """`fn(*args, **kwargs)` on the chat lane — chat, relay, diagnostics."""
    return await _in_lane("chat", fn, args, kwargs)


async def in_grant_lane(fn, *args, **kwargs):
    """`fn(*args, **kwargs)` on the grant lane — a sign-out, an identity's
    rotation, an account written."""
    return await _in_lane("grant", fn, args, kwargs)


async def in_covers_lane(fn, *args, **kwargs):
    """`fn(*args, **kwargs)` on the covers lane — what the database answers a
    cover route at once."""
    return await _in_lane("covers", fn, args, kwargs)


async def in_health_lane(fn, *args, **kwargs):
    """`fn(*args, **kwargs)` on the health lane — what /health asks."""
    return await _in_lane("health", fn, args, kwargs)


async def in_looks_lane(fn, *args, **kwargs):
    """`fn(*args, **kwargs)` on the looks lane — a cover or a photo looked
    for on a disk, encoded, fetched."""
    return await _in_lane("looks", fn, args, kwargs)


def run_on_lane(name: str, fn) -> None:
    """`fn()` on the calling thread, which is the lane's for its life: a
    thread its module starts itself (the tracker's writer)."""
    _lane.name = name
    fn()


def on_chat_lane(fn, *args, **kwargs):
    """`fn(*args, **kwargs)` on the chat lane, waited for by a thread that
    is not the loop's (a Listener's): in_chat_lane for a blocking caller."""
    return _lane_executors["chat"].submit(functools.partial(fn, *args, **kwargs)).result()


def _answering(pool, conn):
    """`conn`, or a new one where the server holds it no more. The listen
    lane's connection rests from one listen to the next with nobody else to
    find it dead, and the first to find out would be a listen — of a server
    lost with no word on the socket too, which LivePool does not see."""
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
        return conn
    except LOST_CONNECTION as e:
        logger.info("listen-lane connection lost since its last write (%s): another is opened", type(e).__name__)
        pool.putconn(conn, close=True)
        return pool.getconn()


@contextmanager
def get_conn():
    """Get a connection from the pool — a lane's own on one of its threads,
    else the shared one, waited for. Returns to pool on exit."""
    pool = _get_pool()
    conn = pool.getconn()
    if getattr(_lane, "name", None) == "listen":
        conn = _answering(pool, conn)
    try:
        conn.autocommit = True
        yield conn
    finally:
        pool.putconn(conn)


@contextmanager
def transaction(cursor_factory=None):
    """A cursor on a pooled connection inside ONE transaction: committed when
    the block ends, rolled back when it raises. The connection goes back to
    the pool in autocommit — the pool's contract with every other caller."""
    with get_conn() as conn:
        conn.autocommit = False
        try:
            with conn.cursor(cursor_factory=cursor_factory) as cur:
                yield cur
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.autocommit = True


def db_query(sql: str, params=None) -> list[dict]:
    """Execute a SELECT query, return list of dicts."""
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(sql, params)
            return [dict(row) for row in cur.fetchall()]


def db_query_one(sql: str, params=None) -> Optional[dict]:
    """Execute a SELECT query, return first row as dict or None."""
    rows = db_query(sql, params)
    return rows[0] if rows else None


def db_query_with_ef_search(sql: str, params, ef_search: int) -> list[dict]:
    """
    Run a SELECT with hnsw.ef_search raised for the statement (pgvector's
    default 40 is "single nearest match" tuning); iterative_scan keeps the
    graph walk going when post-scan filters eat into the first wave.

    Pool connections are autocommit; SET LOCAL only takes effect inside an
    explicit transaction, so toggle autocommit off, set the GUCs, run the
    query, commit, and restore the connection for the next caller.
    """
    with get_conn() as conn:
        conn.autocommit = False
        try:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute("SET LOCAL hnsw.ef_search = %s", (ef_search,))
                cur.execute("SET LOCAL hnsw.iterative_scan = relaxed_order")
                cur.execute(sql, params)
                rows = [dict(r) for r in cur.fetchall()]
            conn.commit()
            return rows
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.autocommit = True


def db_execute(sql: str, params=None) -> Optional[dict]:
    """Execute INSERT/UPDATE/DELETE. Returns first row if RETURNING is used."""
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(sql, params)
            if cur.description:
                row = cur.fetchone()
                return dict(row) if row else None
            return None


def diag_record(kind: str, detail: dict) -> None:
    """A local incident for support diagnostics (desktop/p2p/diag_events):
    a failed walk or slice run, a LISTEN that stopped. What reports it goes
    on whatever the database says: a run fails mostly while it is gone, and
    the incident then has the log line the run wrote, as the launcher's
    recorder spools it (diag_events.record_or_spool) — a Docker node has no
    reader for a spool."""
    from desktop.p2p import diag_events
    try:
        with get_conn() as conn:
            diag_events.record(conn, kind, detail)
    except psycopg2.Error as e:
        logger.warning("diag: the incident %s was not recorded — the database refused it (%s)", kind, e)


# What stopped listening in this process, by its listener's name (B-379): a
# handler's bug drops its channel and a listener's own bug ends it, each for
# the process's life — so the state is the process's too, and a restart, its
# fix, starts with none. More › This machine says it (routers/settings), told
# by the hooks, in-process: a NOTIFY would reach no listener that stopped.
_stopped_lock = threading.Lock()
_stopped: dict = {}
_stopped_hooks: list = []
# The launcher's own loops, as it last said (B-390, launcher_stopped)
_launcher_stopped: list = []


def listen_stopped(name: str, channels: Sequence[str], e: BaseException) -> None:
    """`name`'s `channels` heard no more, after `e` (Listener._stopped; the
    backend's asyncio loops through sync_walk.listen's `on_stopped`): one stop
    of the listener's, each kept with its own error and moment."""
    with _stopped_lock:
        entry = _stopped.setdefault(name, {"name": name, "stops": []})
        entry["stops"].append({"channels": list(channels), "error": type(e).__name__,
                               "at": datetime.now(timezone.utc).isoformat()})
        hooks = list(_stopped_hooks)
    for hook in hooks:
        hook()


def listen_resumed(name: str) -> None:
    """`name` listens again — its owner made it anew in this process (a
    background loop switched off and on, a client restarted after a key's
    rotation): what it served is heard again, so its stops are no longer
    said. The hooks are told only where there were some."""
    with _stopped_lock:
        if _stopped.pop(name, None) is None:
            return
        hooks = list(_stopped_hooks)
    for hook in hooks:
        hook()


def launcher_stopped(stopped: list) -> None:
    """What stopped listening in the launcher's process, the whole set as it
    said it last (desktop/backend_serve.read_stopped's): held beside this
    process's own, and the hooks told where it moved. A launcher's start
    says it again, so this process's state is the launcher's too."""
    global _launcher_stopped
    with _stopped_lock:
        if stopped == _launcher_stopped:
            return
        _launcher_stopped = stopped
        hooks = list(_stopped_hooks)
    for hook in hooks:
        hook()


def listeners_stopped() -> list:
    """What stopped listening in this process and in its launcher's, by
    listener, the first stop first."""
    with _stopped_lock:
        entries = [*_stopped.values(), *_launcher_stopped]
        return sorted(({"name": e["name"], "stops": [dict(s) for s in e["stops"]]} for e in entries),
                      key=lambda e: e["stops"][0]["at"])


def on_listen_stopped(hook: Callable[[], None]) -> None:
    """`hook()` after every stop, on the thread or loop that stopped."""
    with _stopped_lock:
        _stopped_hooks.append(hook)


class Listener:
    """A thread LISTENing on `channels` until stop(). `on_notify(notifies)`
    runs on it once per channel with that channel's notifies that arrived
    since its last call — a burst that lands during one call is cleared
    together — and `on_connect()` on each (re)connect, since a NOTIFY
    reaches only a live listener: what was sent while the connection was
    down is swept there.

    It blocks on its connection and on a wake socket, never on a timeout:
    stop() closes the socket's other end and the thread ends at once. The
    flag each listener used to look at between 1-5 s selects kept the
    backend's stop waiting on them in turn, five seconds in all on a Mac
    (2026-10-25). Through the selectors module's default, as every wait on
    HQPlayer (hqplayer_client.wait_on): select.select refuses a descriptor
    past 1023. Keepalives on the connection: an idle socket reaped without
    an RST would swallow every later NOTIFY.

    Only the database's trouble is outlived (B-376), as sync_walk.listen
    does on the asyncio side. The connection's loss is said once, as a
    warning, and the connection made again after RETRY_S, doubling to
    RETRY_MAX_S while it is refused; its return is said. A handler that meets
    the database away (or the pool all in use) is said as a warning too, and
    the connection, which did nothing wrong, listens on — but for the sweep,
    which is made again on a connection made again after RETRY_S, doubling
    too, said once until a sweep holds. With `notify_sweeps` the
    notify's handler is a sweep too — it reads the whole state its channel
    announces, never the notifies — and one that fails is made again the
    same way: the move it missed would otherwise wait for the next NOTIFY of
    its kind. Anything else is a bug, said with its traceback and reported
    once as a `listen.stopped` incident (support diagnostics, diag_record)
    and said on More › This machine until a restart (listen_stopped):
    said again at each NOTIFY, or retried for ever, it would be the log's
    noise and still a bug. A handler's bug drops its channel alone —
    UNLISTENed, the other channels listen on, the listener ends with the
    last; the listener's own (its connect, its sweep) ends it. `on_end()`
    runs on its thread as it ends, whatever ended it (the stop included): a
    state its owner keeps for the listener's life is let go there.
    """

    RETRY_S = 1
    RETRY_MAX_S = 30
    # Busy when its stop comes — in a handler, or in a connect: the stop waits
    # this long, then leaves it to end (the thread is a daemon) and says so
    STOP_WAIT_S = 2

    def __init__(self, name: str, channels: tuple, on_notify: Callable[[list], None],
                 on_connect: Optional[Callable[[], None]] = None, notify_sweeps: bool = False,
                 on_end: Optional[Callable[[], None]] = None) -> None:
        self.name = name
        self.channels = channels
        self.on_notify = on_notify
        self.on_connect = on_connect
        self.on_end = on_end
        self.notify_sweeps = notify_sweeps
        self._thread: Optional[threading.Thread] = None
        self._wake: Optional[socket.socket] = None
        self._listening = threading.Event()
        self._down = False

    def returns(self) -> bool:
        """Whether its connection is lost and its return still to come: what
        `on_connect` will sweep may wait for that."""
        return self._down

    def start(self) -> None:
        if self._thread is not None:
            return
        listen_resumed(self.name)
        self._listening = threading.Event()
        self._wake, heard = socket.socketpair()
        self._thread = threading.Thread(target=self._run, args=(heard,), daemon=True,
                                        name=self.name)
        self._thread.start()

    def wait_listening(self) -> None:
        """Until its LISTENs are first in place — a NOTIFY from then on is
        heard — or its thread ended without them."""
        self._listening.wait()

    def stop(self) -> None:
        thread, wake = self._thread, self._wake
        if thread is None:
            return
        self._thread = self._wake = None
        wake.close()
        thread.join(self.STOP_WAIT_S)
        if thread.is_alive():
            logger.warning("%s: still busy %g s after the stop", self.name, self.STOP_WAIT_S)

    def _run(self, wake: socket.socket) -> None:
        live = list(self.channels)  # less a channel whose handler failed
        failing = False             # the trouble said, its end not yet
        lost = 0                    # connections lost or refused, in a row
        swept = 0                   # sweeps failed on connections that held, in a row
        with selectors.DefaultSelector() as sel:
            sel.register(wake, selectors.EVENT_READ)
            try:
                while True:
                    conn = None
                    try:
                        conn = psycopg2.connect(settings.database_url, keepalives=1,
                                                keepalives_idle=30, keepalives_interval=10,
                                                keepalives_count=3)
                        conn.set_isolation_level(psycopg2.extensions.ISOLATION_LEVEL_AUTOCOMMIT)
                        with conn.cursor() as cur:
                            for channel in live:
                                cur.execute(f"LISTEN {channel}")
                        self._listening.set()
                        self._down = False
                        lost = 0
                        if sel.select(0):            # stopped while it connected
                            return
                        # The sweep is the connect's last step: one that
                        # failed is made again on a new connection, or what
                        # came while it was down waits for the next NOTIFY.
                        trouble = self._db_trouble(self.on_connect)
                        if trouble is None:
                            swept = 0
                            if failing:
                                logger.info("%s: listening again", self.name)
                                failing = False
                            trouble = self._heard(conn, sel, wake, live)
                            if trouble is None:      # stopped, or no channel left
                                return
                        swept += 1
                        self._down = True
                        wait = self._wait(swept)
                        if not failing:
                            logger.warning("%s: its sweep failed — swept again on a connection made in %g s: %s",
                                           self.name, wait, str(trouble).strip())
                        failing = True
                    except LOST_CONNECTION as e:
                        if sel.select(0):            # stopped meanwhile: nothing to retry or say
                            return
                        self._down = True
                        lost += 1
                        wait = self._wait(lost)
                        if not failing:
                            logger.warning("%s: %s — connecting again in %g s, doubling to %g s", self.name,
                                           str(e).strip(), wait, self.RETRY_MAX_S)
                        failing = True
                    except Exception as e:
                        if sel.select(0):
                            return
                        logger.exception("%s failed — the LISTEN on %s ended: nothing said there is heard "
                                         "until a restart", self.name, ", ".join(live))
                        self._stopped(live, e)
                        return
                    finally:
                        if conn is not None:
                            conn.close()
                    if sel.select(wait):
                        return
            finally:
                wake.close()
                self._down = False              # nor for a return
                self._listening.set()           # nothing waits for a LISTEN that will not come
                if self.on_end is not None:
                    self.on_end()

    def _heard(self, conn, sel, wake: socket.socket, live: list) -> Optional[Exception]:
        """`conn`'s notifies handled, a channel's at a time, until the stop
        or the last channel dropped (None) or a notify's sweep that met the
        database away (its error)."""
        # By its number: a connection psycopg2 found broken refuses
        # fileno(), and the key would stay behind
        fd = conn.fileno()
        sel.register(fd, selectors.EVENT_READ)
        try:
            while not any(key.fileobj is wake for key, _ in sel.select()):
                conn.poll()
                by_channel: dict = {}
                for note in conn.notifies:
                    by_channel.setdefault(note.channel, []).append(note)
                conn.notifies.clear()
                for channel, notifies in by_channel.items():
                    # A note's channel is the server's, folded to lower case:
                    # every name LISTENed here is written so
                    if channel not in live:          # dropped while these were on their way
                        continue
                    try:
                        trouble = self._db_trouble(self.on_notify, notifies)
                    except Exception as e:
                        if any(key.fileobj is wake for key, _ in sel.select(0)):
                            return None              # stopped meanwhile: nothing to say
                        live.remove(channel)
                        logger.exception("%s: its handler failed on %s — %s", self.name, channel,
                                         "that channel dropped, the rest listen on" if live
                                         else "the last channel dropped, the listener ends")
                        self._stopped([channel], e)
                        if not live:
                            return None
                        with conn.cursor() as cur:
                            cur.execute(f"UNLISTEN {channel}")
                        continue
                    if trouble is not None and self.notify_sweeps:
                        return trouble
                    if trouble is not None:
                        logger.warning("%s: its handler failed: %s", self.name, str(trouble).strip())
            return None
        finally:
            sel.unregister(fd)

    def _stopped(self, channels: list, e: Exception) -> None:
        diag_record("listen.stopped", {"listener": self.name, "channels": list(channels),
                                       "error": type(e).__name__})
        listen_stopped(self.name, channels, e)

    def _wait(self, failed: int) -> float:
        """The wait after the `failed`th failure in a row: RETRY_S up to the
        first, doubling after it to RETRY_MAX_S."""
        return min(self.RETRY_S * 2 ** max(failed - 1, 0), self.RETRY_MAX_S)

    @staticmethod
    def _db_trouble(handler, *args) -> Optional[Exception]:
        """`handler(*args)`; the database's trouble it met — a connection
        the pool held went with a PostgreSQL restart, the pool all in use —
        or None. Anything else it raises is a bug, and propagates."""
        if handler is None:
            return None
        try:
            handler(*args)
        except NO_ANSWER as e:
            return e
        return None


# The launcher's word on its own loops (B-390), heard where a launcher runs
# this backend: a Docker node's loops run in this process, recorded above
_launcher_listener: Optional[Listener] = None


def hear_the_launcher() -> None:
    """Launcher mode, at the start (blocking): the launcher's set heard, and
    asked for at each connect — the launcher's loops tell it at each of
    theirs, so whichever connects second is heard. Returns once the LISTEN
    is in place: the start's announcement, which the launcher answers with
    its set whatever its loops (service_manager._backend_up), comes after."""
    global _launcher_listener
    from desktop import backend_serve

    def heard(notifies: list) -> None:
        # The whole set each time, the newest last: of the words one read
        # brought, the newest that is a set holds, and each that is not one
        # is said — a foreign word after a set hides neither
        newest = None
        for note in notifies:
            stopped = backend_serve.read_stopped(note.payload)
            if stopped is None:
                logger.warning("launcher-listen: a word that is not the launcher's set (%d characters) — dropped",
                               len(note.payload))
            else:
                newest = stopped
        if newest is not None:
            launcher_stopped(newest)

    def ask() -> None:
        db_execute("SELECT pg_notify(%s, '')", (backend_serve.ASK_CHANNEL,))

    _launcher_listener = Listener("launcher-listen", (backend_serve.STOPPED_CHANNEL,), heard, on_connect=ask)
    _launcher_listener.start()
    _launcher_listener.wait_listening()


def stop_hearing_the_launcher() -> None:
    if _launcher_listener is not None:
        _launcher_listener.stop()
