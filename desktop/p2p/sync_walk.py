"""The sync walk — the PULL side of the P2P protocol, one implementation for
both runtimes.

The launcher's P2PManager ran this walk from the start; the Docker backend
only served pulls and accepted carry, so the master's phantom layer could
receive what peers held first-hand only when a peer chose to carry it
(found 2026-09-08). The walk lives here and is IMPORTED by both — never
copied (the mirror rule in CLAUDE.md) — so the two surfaces walk the network
identically.

What a run does, in order (`SyncWalk.run`):

1. manual peers, then LAN peers (the launcher's beacon; a Docker node has
   no LAN tier — containers cannot broadcast);
2. tier A: ONE DHT node-key lookup plus the Worker directory's volunteers,
   probed concurrently, drained one at a time (each node's inventory
   answers for the whole library at once); the reply doubles as this run's
   network-size sample (network_size);
3. tier B: engaged artists still missing analysis, through their own DHT
   keys — only under the rare-mode verdict;
4. a reachable peer that speaks `carry` is offered our first-hand canon
   analysis (push-seeding — nobody can pull from a node behind CGNAT).

Each peer reached is asked about the gap set — the tracks of artists with a
track missing analysis, split into the CORE (tracks of engaged artists) and
the phantom BULK, both priced against the peer's holdings filter
(sync_queries.gap_tracks_sql). The set is read only once a peer needs it,
once a run, and again only after a peer imported something (`_Plan`); one
statement the server keeps for the run and each peer reads a batch at a time
(HeldGaps): on the master's copy 3.35 M tracks, ~2.5 s to read and ~1 s a pass, never all in this
process (WALK-GAPS-1). A run whose peers have nothing new reads it not at
all. A peer that had nothing new
keeps a note of the holdings filter its ask was tested against (`_EmptyNote`):
while it answers that it holds the same (`_holds_the_same`) it is asked only
about the tracks written here since (minted, or re-keyed by the canon), and
not at all when there are none (BACKGROUND-COST-1, B-178).

Runtime differences are injected, never branched on: the DHT service (both
runtimes have one with the same surface), LAN discovery, manual peers, the
address skip list, the sharing switch, diagnostics, the post-run hook.
Peer-search memory is address-keyed and in-process — never per-peer sync
state (a peer already drained is the wrong place to look for the
remainder; a "known peers book" would collect dead nodes).

psycopg2.connect() is a sync C-call: invoked from a coroutine it blocks the
event loop until the TCP/auth handshake returns (seconds during a backend
restart), and every `call_soon_threadsafe` from another thread queues
behind it. Every DB helper below is blocking by design and runs in the
executor (`SyncWalk._db`).
"""

import asyncio
import json
import logging
import selectors
import socket
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from typing import Awaitable, Callable, Iterable, Optional
from urllib.parse import urlsplit

import psycopg2
import psycopg2.extensions

from desktop.api_client import PEER_SESSION_S, BackendAPIClient
from desktop.p2p import intake, load_meter, master_hint, network_size, node_hints, sync_queries
from desktop.p2p.addrs import canon_host, fmt_addr
from desktop.p2p.bloom import BloomFilter
from desktop.sync_client import (HOLDINGS_MAX_AGE_S, SEGMENT_PULL_BATCH, Gaps, SyncClient,
                                 batch_roots, capabilities_of, holdings_filters, holdings_key,
                                 seal_authors)

logger = logging.getLogger(__name__)

# What is kept of the carriers' carry filters between runs: the last met,
# while their bits fit — a broad carrier's known part is megabytes (3.8M pairs
# ≈ 4.5 MB of bits), and a reply may be 16 MiB (api_client._PEER_BOUNDS).
CARRY_FILTERS_KEPT_BYTES = 48 * 1024 * 1024
# And of the peers' holdings filters: a broad peer's are some megabytes, a
# reply may be 64 MiB, a filter of zeros packs to nothing on the wire, and one
# address may answer under as many keys as it makes.
HOLDINGS_KEPT_BYTES = 48 * 1024 * 1024


def _kept_bytes(filters) -> int:
    """The bits of every filter in a peer's published set."""
    if isinstance(filters, BloomFilter):
        return len(filters.bits)
    return sum(map(_kept_bytes, filters.values())) if isinstance(filters, dict) else 0


class KeptFilters(OrderedDict):
    """Peers' published filters by holdings_key, the last met of them within
    `limit()` bytes; the one just put is kept whatever its size."""

    def __init__(self, limit: Callable[[], int]):
        super().__init__()
        self._limit = limit

    def get(self, key, default=None):
        if key in self:
            self.move_to_end(key)
        return super().get(key, default)

    def __setitem__(self, key, filters) -> None:
        super().__setitem__(key, filters)
        self.move_to_end(key)
        while len(self) > 1 and sum(map(_kept_bytes, self.values())) > self._limit():
            self.popitem(last=False)

# How many residual artists get a targeted per-artist DHT lookup after node
# discovery has been drained. Each lookup costs a get_peers timeout, and only
# the rare tail is announced by key at all — so this stays a probe, not a
# sweep. Sized ~2 waves of the DHT batch concurrency (20).
_DHT_TAIL_PROBE = 50

# The first sync waits for a SOURCE — a LAN peer's beacon or the DHT
# bootstrap — not for a fixed delay; this caps the wait for a node with
# neither (the directory tier needs no local state at all).
FIRST_SYNC_MAX_DELAY = 60

# Peer-search memory (process lifetime, address-keyed, never per-peer sync
# state). A dead address backs off — a DHT entry outlives its node by up to
# 30 min, so every lookup keeps returning it — and a peer that answered
# with nothing for us is asked only about what changed: the tracks written
# here since (minted, re-keyed), while it holds the same (_EmptyNote). The note
# lapses after EMPTY_PEER_TTL, the backstop for a gap that is not a new track
# (an analysis dropped here, a methodology moved): then the full ask.
UNREACHABLE_BACKOFF_BASE = 30 * 60
UNREACHABLE_BACKOFF_MAX = 24 * 3600
EMPTY_PEER_TTL = 6 * 3600
PROBE_CONCURRENCY = 8

# A carry push fits every carrier's body cap — a launcher's peer server
# takes 1 MiB (aiohttp's client_max_size) — with room for the envelope.
PUSH_MAX_BYTES = 900 * 1024


def push_parts(payload: dict) -> list:
    """`payload` (pull-shaped) cut into parts of at most PUSH_MAX_BYTES of
    items each, in order, each with the `batches` entries its items' seals
    reference and the `authors` entries of the authors they name. An item
    larger than the bound alone is a part of its own."""
    batches = payload.get("batches") or {}
    authors = payload.get("authors") or {}
    parts, items, roots, named, size = [], [], set(), set(), 0

    def close():
        parts.append({**payload, "items": items,
                      "batches": {r: batches[r] for r in roots if r in batches},
                      "authors": {a: authors[a] for a in named if a in authors}})

    def weight(item, roots_new, named_new) -> int:
        return (len(json.dumps(item)) + sum(len(json.dumps(batches.get(r))) for r in roots_new)
                + sum(len(json.dumps(authors.get(a))) for a in named_new))

    for item in payload.get("items") or []:
        mine, by = batch_roots(item), seal_authors(item)
        n = weight(item, mine - roots, by - named)
        if items and size + n > PUSH_MAX_BYTES:
            close()
            items, roots, named, size = [], set(), set(), 0
            n = weight(item, mine, by)
        items.append(item)
        roots |= mine
        named |= by
        size += n
    if items:
        close()
    return parts


# Each exchange with a peer has its own deadline, and each peer's session
# one too (desktop/api_client.py, PEER_SESSION_S); a run ends by this, so
# no set of peers holds the walk — or the triggers merged behind it.
RUN_MAX_S = 60 * 60

# Mirrors _DEFAULTS["sync.auto_interval_min"] in backend/routers/settings.py
# — keep in sync so the UI's displayed default and the actual cadence match
# on a fresh install (no user_settings row yet).
AUTO_SYNC_INTERVAL_DEFAULT_MIN = 30


# ---------------------------------------------------------------------------
# Blocking DB helpers — one short-lived autocommit connection each, always
# called through SyncWalk._db (the executor) from coroutine code.
# ---------------------------------------------------------------------------

def _connect(dsn: str):
    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    return conn


def read_setting(dsn: str, key: str):
    conn = _connect(dsn)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT value FROM user_settings WHERE key = %s", (key,))
            row = cur.fetchone()
            return row[0] if row else None
    finally:
        conn.close()


def peer_refused(dsn: str, pubkey: str) -> bool:
    """A peer banned here (identity_registry.refused), as every lane of this
    node's peer surface refuses it."""
    from desktop.p2p import identity_registry
    conn = _connect(dsn)
    try:
        return identity_registry.refused(conn, pubkey)
    finally:
        conn.close()


def write_settings(dsn: str, values: dict) -> None:
    conn = _connect(dsn)
    try:
        with conn.cursor() as cur:
            for key, value in values.items():
                cur.execute(
                    """
                    INSERT INTO user_settings (key, value)
                    VALUES (%s, %s::jsonb)
                    ON CONFLICT (key) DO UPDATE
                        SET value = EXCLUDED.value,
                            updated_at = CURRENT_TIMESTAMP
                    """,
                    (key, json.dumps(value)),
                )
    finally:
        conn.close()


def read_auto_sync_interval(dsn: str) -> Optional[int]:
    """sync.auto_interval_min: the default without a row, None when the
    row says null (explicitly disabled)."""
    conn = _connect(dsn)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT value FROM user_settings WHERE key = %s",
                        ("sync.auto_interval_min",))
            row = cur.fetchone()
        if row is None:
            return AUTO_SYNC_INTERVAL_DEFAULT_MIN
        if row[0] is None:
            return None
        return int(row[0]) if row[0] else None
    finally:
        conn.close()


def write_sync_status(dsn: str, started: datetime, items: int) -> None:
    """Persist sync.last_at + items_received, fire sautium_sync_done (the
    backend's SSE bridge and background enrichment's wake)."""
    conn = _connect(dsn)
    try:
        with conn.cursor() as cur:
            for key, value in (("sync.last_at", started.isoformat()),
                               ("sync.last_items_received", int(items))):
                cur.execute(
                    """
                    INSERT INTO user_settings (key, value)
                    VALUES (%s, %s::jsonb)
                    ON CONFLICT (key) DO UPDATE
                        SET value = EXCLUDED.value,
                            updated_at = CURRENT_TIMESTAMP
                    """,
                    (key, json.dumps(value)),
                )
            cur.execute("NOTIFY sautium_sync_done")
    finally:
        conn.close()


def gaps_at(dsn: str):
    """The instant a gap set read now answers for (sync_queries.gaps_at)."""
    conn = _connect(dsn)
    try:
        return sync_queries.gaps_at(conn)
    finally:
        conn.close()


def gaps_since(dsn: str, since, searches: bool = False) -> Gaps:
    """The core and the bulk among the tracks written here at or after
    `since` that miss analysis (sync_queries.get_incomplete_since); no bulk
    while the owner keeps the phantom layer off, as open_gaps; lyric vectors
    too where the walk pulls them (`searches`, sync_queries.pulls_lyrics)."""
    conn = _connect(dsn)
    try:
        phantoms = sync_queries.phantom_layer_on(conn)
        rows = sync_queries.get_incomplete_since(conn, since, phantoms,
                                                 sync_queries.pulls_lyrics(conn, searches))
    finally:
        conn.close()
    return Gaps([r["track"] for r in rows if r["core"]],
                [r["track"] for r in rows if not r["core"]] if phantoms else [])


# Rows of the gap set a fetch brings into this process: a run holds one batch,
# never the set (millions of ids on a node with the phantom layer).
GAP_BATCH = 10_000


class HeldGaps(Gaps):
    """The run's gap set (sync_queries.gap_tracks_sql) as PostgreSQL holds it
    for the run: a server-side cursor WITH HOLD — the statement runs once,
    its rows kept by the server past the statement's own transaction, so no
    transaction stays open while peers are asked — and SCROLL, so each peer
    reads it from its start, GAP_BATCH rows at a time. Its connection is the
    run's, given back by close(). Counts its core on its first full read."""

    def __init__(self, conn, cursor, total: int):
        self._conn, self._cursor = conn, cursor
        self.total = total
        self.core_n: Optional[int] = None

    def batches(self):
        self._cursor.scroll(0, mode="absolute")
        core = 0
        while rows := self._cursor.fetchmany(GAP_BATCH):
            core += sum(1 for _, c in rows if c)
            yield rows
        self.core_n = core

    def close(self) -> None:
        self._conn.close()


def open_gaps(dsn: str, searches: bool = False) -> Gaps:
    """The full gap set, read now: every track of an artist with a track
    missing analysis, core and bulk (sync_queries.gap_tracks_sql) — the
    engaged tracks alone, all core, while the owner keeps the phantom layer
    off, as the carry offer does; missing lyric vectors too where the walk
    pulls them (`searches`, sync_queries.pulls_lyrics)."""
    conn = _connect(dsn)
    try:
        phantoms = sync_queries.phantom_layer_on(conn)
        lyrics = sync_queries.pulls_lyrics(conn, searches)
        with conn.cursor() as cur:
            cur.execute(sync_queries.GAP_SET_SESSION)
        cursor = conn.cursor("walk_gaps", scrollable=True, withhold=True)
        cursor.itersize = GAP_BATCH
        cursor.execute(sync_queries.gap_tracks_sql(phantoms, lyrics))
        with conn.cursor() as cur:
            cur.execute('MOVE FORWARD ALL IN "walk_gaps"')
            total = cur.rowcount
    except BaseException:
        conn.close()
        raise
    return HeldGaps(conn, cursor, total)


def enriched_artist_uuids(dsn: str) -> list[str]:
    conn = _connect(dsn)
    try:
        return sync_queries.get_enriched_artist_uuids(conn)
    finally:
        conn.close()


def announce_tail_uuids(dsn: str) -> list[str]:
    """Rare-artist tail for DHT announcing, sized by sync.announce_limit
    (0/null = node key only)."""
    conn = _connect(dsn)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT value FROM user_settings WHERE key = %s",
                        ("sync.announce_limit",))
            row = cur.fetchone()
        limit = int(row[0]) if row and row[0] else 0
        return sync_queries.get_announce_tail_uuids(conn, limit)
    finally:
        conn.close()


def rare_search_uuids(dsn: str) -> list[str]:
    """Engaged artists with an audio gap, rarest first — the ones worth an
    exact DHT key (sync_queries.get_rare_search_uuids)."""
    conn = _connect(dsn)
    try:
        return sync_queries.get_rare_search_uuids(conn)
    finally:
        conn.close()


def _readable_or_woken(conn, heard) -> None:
    """Block until `conn` (a psycopg2 connection) has something to read or
    `heard`'s other end is closed. Through selectors' default, epoll or
    kqueue (select() only on Windows): select.select refuses a descriptor
    past 1023, and a peer surface holds thousands of connections. `heard`
    is this thread's to close: closed under another thread's wait, the
    descriptor would leave the wait with nothing to end it."""
    try:
        with selectors.DefaultSelector() as sel:
            sel.register(conn, selectors.EVENT_READ)
            sel.register(heard, selectors.EVENT_READ)
            sel.select()
    finally:
        heard.close()


async def wait_readable(conn) -> None:
    """Return once `conn` has something to read. The wait is a worker
    thread's, on the connection and on a wake socket, never on a timeout:
    cancelled, this closes the wake's other end and the thread ends with the
    cancel. A select repeated every 5 s to look at a flag kept the backend's
    stop waiting for each such thread — asyncio.run's close joins them —
    up to the 5 s (B-155)."""
    wake, heard = socket.socketpair()
    try:
        await asyncio.get_running_loop().run_in_executor(None, _readable_or_woken, conn, heard)
    finally:
        wake.close()


# The database's trouble — PostgreSQL restarted, the socket dropped, a
# statement it failed (OperationalError is its class for all of them) — is
# the one failure a LISTEN loop outlives, on a new connection: anything
# else is a bug — its channel dropped, or the loop ended when the bug is the
# loop's own step, said and reported (B-376: a bug said at debug and retried every
# 5 s hung a test file 45 minutes, and on a launcher would have left every
# channel of its loop deaf, nothing in the log).
LOST_CONNECTION = (psycopg2.OperationalError, psycopg2.InterfaceError)
RECONNECT_FIRST_S = 1
RECONNECT_MAX_S = 30


async def listen(db_dsn: str, channels: Iterable[str],
                 on_notes: Callable[[object, list], Awaitable[None]],
                 running: Callable[[], bool],
                 on_listening: Optional[Callable[[], None]] = None,
                 diag_record: Optional[Callable[[str, dict], None]] = None,
                 on_stopped: Optional[Callable[[list, BaseException], None]] = None) -> None:
    """LISTEN on `channels` while `running()`, awaiting `on_notes(conn,
    notes)` once per channel with that channel's notifies each read
    collected — on the event loop, so anything long is a task; `conn` is
    idle between the waits, free for a query, and the notifies a query
    collects are taken before the next wait. Waits on the socket until it
    has something to read (wait_readable), so the task's cancel ends the
    wait at once. `on_listening` runs each time the LISTENs are in place,
    the first time and after every reconnect: a state whose change is
    announced by a notify is read again then, so a change no one was
    listening for is not lost.

    The connection's loss — or the wait's own socket refused it, the
    process out of descriptors — is said once, as a warning, and the
    connection made again after RECONNECT_FIRST_S, doubling to
    RECONNECT_MAX_S while it is refused; its return is said at its first
    wait that worked. A handler that meets the database's trouble on another
    connection is said as a warning, and this one listens on. Anything else
    is a bug, said with its traceback and reported once as a
    `listen.stopped` incident through `diag_record` (support diagnostics)
    and to `on_stopped(channels, error)`, the process's own record of what
    stopped (the backend's: db_pool.listen_stopped; the launcher's:
    backend_serve.LoopsStopped, which tells its backend — either said on
    This machine).
    A handler's bug drops its channel alone: UNLISTENed, the other channels
    listen on, the loop ends with the last. The loop's own (its connect,
    `on_listening`) ends it: it propagates, a note naming the channels, for
    the task's owner to say."""
    live = list(channels)       # less a channel whose handler failed
    lost = 0                    # connections lost or refused in a row

    def connected():
        # Keepalives: an idle socket reaped without an RST would hold the
        # wait for ever, the loss never seen
        conn = psycopg2.connect(db_dsn, connect_timeout=5, keepalives=1, keepalives_idle=30,
                                keepalives_interval=10, keepalives_count=3)
        try:
            conn.set_isolation_level(psycopg2.extensions.ISOLATION_LEVEL_AUTOCOMMIT)
            with conn.cursor() as cur:
                for channel in live:
                    cur.execute(f"LISTEN {channel}")
        except BaseException:
            conn.close()
            raise
        return conn

    def unlisten(conn, channel: str) -> None:
        with conn.cursor() as cur:
            cur.execute(f"UNLISTEN {channel}")

    while running():
        conn, wait = None, None
        try:
            conn = await asyncio.to_thread(connected)
            if not running():
                return
            if on_listening:
                on_listening()
            while running():
                if not conn.notifies:
                    try:
                        await wait_readable(conn)
                    except OSError as e:
                        # The wait's own socket refused — a busy peer node
                        # out of descriptors: the environment's, not a bug
                        raise psycopg2.OperationalError(f"the wait's socket: {e}") from e
                    if lost:
                        # Back once a wait has worked, not at the connect:
                        # one that holds while its wait is refused, round
                        # after round, keeps doubling
                        logger.info("LISTEN %s: listening again", ", ".join(live))
                        lost = 0
                    conn.poll()
                by_channel: dict = {}
                for note in conn.notifies:
                    by_channel.setdefault(note.channel, []).append(note)
                conn.notifies.clear()
                for channel, notes in by_channel.items():
                    # A note's channel is the server's, folded to lower case:
                    # every name LISTENed here is written so
                    if channel not in live:          # dropped while these were on their way
                        continue
                    try:
                        await on_notes(conn, notes)
                    except LOST_CONNECTION as e:
                        if conn.closed:
                            raise
                        # Another connection's: dropped and made again, this
                        # one would lose what comes meanwhile (db_pool.Listener
                        # does the same)
                        logger.warning("LISTEN %s: a handler failed: %s", channel, str(e).strip())
                    except Exception as e:
                        if not running():            # its owner stopping: nothing to say
                            return
                        live.remove(channel)
                        logger.exception("LISTEN %s: its handler failed — %s", channel,
                                         "that channel dropped, the rest listen on" if live
                                         else "the last channel dropped, the loop ends")
                        await _stopped(diag_record, on_stopped, [channel], e)
                        if not live:
                            return
                        await asyncio.to_thread(unlisten, conn, channel)
        except LOST_CONNECTION as e:
            if not running():
                return
            wait = min(RECONNECT_FIRST_S * 2 ** lost, RECONNECT_MAX_S)
            if not lost:
                logger.warning("LISTEN %s: %s — connecting again in %g s, doubling to %g s",
                               ", ".join(live), str(e).strip(), wait, RECONNECT_MAX_S)
            lost += 1
        except Exception as e:
            e.add_note(f"the LISTEN on {', '.join(live)} ended: nothing said there is heard "
                       f"until a restart")
            await _stopped(diag_record, on_stopped, live, e)
            raise
        finally:
            if conn is not None:
                conn.close()
        if wait is not None:
            await asyncio.sleep(wait)


async def _stopped(diag_record: Optional[Callable[[str, dict], None]],
                   on_stopped: Optional[Callable[[list, BaseException], None]], channels: list,
                   e: Exception) -> None:
    """The `listen.stopped` incident, on a worker thread (the recorders
    connect), and the stop in the process's record."""
    if diag_record:
        await asyncio.to_thread(diag_record, "listen.stopped",
                                {"channels": list(channels), "error": type(e).__name__})
    if on_stopped:
        on_stopped(list(channels), e)


async def listen_notifications(db_dsn: str,
                               handlers: dict[str, Callable[[], None]],
                               running: Callable[[], bool],
                               on_listening: Optional[Callable[[], None]] = None,
                               diag_record: Optional[Callable[[str, dict], None]] = None,
                               on_stopped: Optional[Callable[[list, BaseException], None]] = None) -> None:
    """listen() on every channel in `handlers`, calling a channel's handler
    once per read in which it fired, however many notifies arrived."""

    async def on_notes(_conn, notes: list) -> None:
        handlers[notes[0].channel]()

    await listen(db_dsn, handlers, on_notes, running, on_listening, diag_record, on_stopped)


class DeadAddresses:
    """Discovered addresses (the DHT, the Worker directory, the master hint)
    that did not answer, each backing off 30 min, doubling to a day. One
    record per process, fed by `SyncWalk.connect_peer` — the one place that
    sees how a node answered — and skipped by the walk and the slice source
    finders (desktop/p2p/slice_sources.py) alike, so an address found dead
    is not dialled by the others on their own cadence: a slice cycle woken
    every few seconds by a history import spent a 5 s /health timeout on the
    same dead address per wake (2026-10-07). Manual and LAN peers never
    enter it: they are asked every time."""

    def __init__(self) -> None:
        self._entries: dict[str, tuple[float, int]] = {}   # addr -> (retry_after, strikes)

    def backing_off(self, addr: str) -> bool:
        return self._entries.get(addr, (0.0, 0))[0] > time.time()

    def failed(self, addr: str) -> None:
        """A strike per window, not per probe: the walk and a cycle that
        probed the same address side by side double its delay once."""
        retry_after, strikes = self._entries.get(addr, (0.0, 0))
        now = time.time()
        if retry_after > now:
            return
        delay = min(UNREACHABLE_BACKOFF_BASE * (2 ** strikes), UNREACHABLE_BACKOFF_MAX)
        self._entries[addr] = (now + delay, strikes + 1)

    def answered(self, addr: str) -> None:
        self._entries.pop(addr, None)


@dataclass
class _EmptyNote:
    """A peer that answered with nothing for us: the version of its holdings
    filter the ask was tested against (SyncClient.tested_version: None when it
    was asked without one — no filter, or the exact inventory), the instant
    the gaps it was asked
    about were read at — every track changed before it was in them —, and when
    the note lapses (time.time())."""
    version: Optional[str]
    since: datetime
    until: float


class _Plan:
    """A run's gap set, read when the first peer that needs it is reached and
    again only after a peer imported something — a peer that imported
    nothing left every gap as it was. Held by PostgreSQL for the run
    (HeldGaps), given back when it is read again and at the run's end."""

    def __init__(self, walk: "SyncWalk", progress) -> None:
        self._walk = walk
        self._progress = progress
        self._gaps: Optional[Gaps] = None
        self.at: Optional[datetime] = None

    async def full(self) -> Gaps:
        if self._gaps is None:
            # The walk's heaviest read, after the sources were looked for:
            # held while HQPlayer plays here
            if not await self._walk.hold_for_reads():
                return Gaps()                    # let go by the process's stop
            self.at = await self._walk.db(gaps_at)
            self._progress("Finding tracks needing sync...")
            self._gaps = await self._walk.db(open_gaps, self._walk.searches_lyrics())
            self._progress(f"Need analysis for {self._gaps.total} tracks")
        return self._gaps

    def close(self) -> None:
        """Give the set back: read again when a peer next needs it. On the
        loop: closing a connection sends its Terminate, after the one FETCH a
        cancelled run's thread may still be in (milliseconds); that thread
        then ends on the closed connection, its result read by nobody."""
        gaps, self._gaps = self._gaps, None
        if gaps is not None:
            gaps.close()


class SyncWalk:
    """One node's pull side. Construct once per process, `bind()` on the
    event loop that will run `dispatch_loop`/`interval_loop`, then
    `request(reason)` from anywhere on that loop."""

    def __init__(
        self,
        db_dsn: str,
        *,
        identity: Callable[[], Optional[object]],
        sharing_enabled: Callable[[], bool],
        passing_on: Optional[Callable[[], bool]] = None,
        dht=None,
        lan=None,
        manual_peers: Optional[list[str]] = None,
        skip_addrs: Optional[Callable[[], set[str]]] = None,
        diag_record: Optional[Callable[[str, dict], None]] = None,
        after_run: Optional[Callable[[], Awaitable[None]]] = None,
        on_enriched_count: Optional[Callable[[int], None]] = None,
        searches_lyrics: Callable[[], bool] = lambda: False,
    ):
        """
        identity: () -> peer_auth.PeerIdentity | None — this node as a peer
            CLIENT; also how the walk recognises its own address (a DHT
            lookup returns us too, and the Docker surface has no observed
            external IP to subtract). While it answers None — no account
            yet, no key — the walk asks no peer (has_identity).
        sharing_enabled: the "P2P sharing" switch — off, the walk asks no
            peer and no DHT key and carries nothing, exactly as serving
            stops.
        passing_on: sharing AND "pass on what this node holds" — off while
            sharing is on, the walk still asks and takes, and offers no
            carrier anything of this node's (its owner's switch). Unset, it
            is the sharing switch.
        dht / lan: the runtime's DHTService / LANDiscovery (either None).
        manual_peers: explicit `scheme://host:port` entries, tried first.
        skip_addrs: () -> addresses the DHT may list that are not peers
            worth probing (ourselves through the router, LAN peers by their
            external address, UPnP-mapped Docker ports).
        diag_record: (kind, detail) -> None, executor-safe; a failed run
            becomes a `sync.failed` incident.
        after_run: awaited as a task after every run (the launcher fetches
            MB slices for what the run minted).
        on_enriched_count: told the enriched-artist count after a run that
            imported (the launcher's LAN beacon advertises it).
        searches_lyrics: () -> whether this node searches lyrics — its
            profile runs the text model (a Nano runs none): only such a node
            asks peers for lyric vectors, and only once its owner accepted
            the network's terms (sync_queries.pulls_lyrics). Unset, none.
        """
        self.db_dsn = db_dsn
        self.dht = dht
        self.lan = lan
        self.manual_peers = list(manual_peers or [])
        self._identity = identity
        self._sharing_enabled = sharing_enabled
        self._passing_on = passing_on or sharing_enabled
        self._skip_addrs = skip_addrs
        self._diag_record = diag_record
        self._after_run = after_run
        self._on_enriched_count = on_enriched_count
        self.searches_lyrics = searches_lyrics
        self.dead = DeadAddresses()                            # shared with the slice finders
        # peers' published holdings filters and carriers' carry filters
        self._holdings_cache = KeptFilters(lambda: HOLDINGS_KEPT_BYTES)
        self._carry_filters = KeptFilters(lambda: CARRY_FILTERS_KEPT_BYTES)
        self._taking = intake.Intake(db_dsn)                   # the run's account of what it takes from peers
        self._run_cache: dict = {}                             # the run's reads of what this node holds
        self._empty_peers: dict[str, _EmptyNote] = {}          # addr -> what it had nothing new at
        # Reachable peers met in the current run, (pubkey, host, port): the
        # capture side of the network-size estimate (network_size).
        self._run_sightings: list[tuple[str, str, int]] = []
        self._reasons: set[str] = set()                        # why the queued run was asked for
        self._notify: Optional[asyncio.Event] = None
        self._lock: Optional[asyncio.Lock] = None
        self.first_source: Optional[asyncio.Event] = None      # LAN peer seen / DHT ready
        self._running = False
        self._run_deadline = float("inf")                      # time.monotonic() the current run ends by
        self._no_identity_said = False

    def has_identity(self) -> bool:
        """Whether this node has an identity to ask the network as — the one
        answer the walk and both slice cycles read at the start of a run.

        A node with none dials no peer, not for a /health either (since
        2026-11-24): what it would ask says what its owner has and listens
        to — the tracks with gaps, the names and MBIDs of the owned and
        engaged artists — and a node with no account has no one who agreed
        to that. Before PI-NODE-2D such a dial ended at the peer's
        certificate (the client built with no identity carried no pin), so
        it was true by accident; the peer client since pins and bounds with
        or without an identity (api_client), and the rule is said here. The
        runs start by themselves when the identity appears: the backend's
        follower of that event asks for a run (main._requesters_follow_
        identity → NOTIFY sautium_sync_request), and the walk's end asks the
        cycles. What the node SERVES is another matter, and unchanged."""
        return self._identity() is not None

    # ------------------------------------------------------------ lifecycle

    def bind(self) -> None:
        """Create the loop-bound primitives — on the loop that runs the tasks."""
        self._notify = asyncio.Event()
        self._lock = asyncio.Lock()
        self.first_source = asyncio.Event()
        self._running = True
        if self._reasons:            # a request queued before the loop existed
            self._notify.set()

    def stop(self) -> None:
        self._running = False
        if self._notify:
            self._notify.set()

    @property
    def running(self) -> bool:
        return self._running

    async def db(self, fn, *args):
        """Run a blocking helper of this module with this walk's DSN."""
        return await asyncio.get_event_loop().run_in_executor(
            None, fn, self.db_dsn, *args)

    # ------------------------------------------------------------- triggers

    def request(self, reason: str) -> None:
        """Queue a run and remember why (loop thread). Concurrent reasons
        merge into the one run the dispatcher starts next."""
        self._reasons.add(reason)
        if self._notify:
            self._notify.set()

    async def dispatch_loop(self) -> None:
        """On a queued request, run once, labelled with the merged reasons."""
        while self._running:
            try:
                await self._notify.wait()
                self._notify.clear()
            except asyncio.CancelledError:
                break
            if not self._running:
                break
            reasons = "+".join(sorted(self._reasons)) or "request"
            self._reasons.clear()
            await self.run_once(trigger=reasons)

    async def interval_loop(self) -> None:
        """Periodic runs on sync.auto_interval_min, re-read each cycle so a
        settings change applies at the next interval. The first run waits
        for the first SOURCE — a LAN peer's beacon or the DHT bootstrap sets
        `first_source` — capped by FIRST_SYNC_MAX_DELAY for a node with
        neither."""
        try:
            await asyncio.wait_for(self.first_source.wait(),
                                   timeout=FIRST_SYNC_MAX_DELAY)
        except asyncio.TimeoutError:
            pass
        except asyncio.CancelledError:
            return

        while self._running:
            interval_min = await self.db(read_auto_sync_interval)
            if interval_min and interval_min > 0:
                await self.run_once(trigger="auto")
                sleep_for = interval_min * 60
            else:
                sleep_for = 60  # re-check the setting every minute when disabled
            try:
                await asyncio.sleep(sleep_for)
            except asyncio.CancelledError:
                break

    async def run_once(self, trigger: str) -> None:
        """One run, serialised: concurrent triggers merge into the run in
        progress rather than queueing behind it. Persists sync.last_at and
        sync.last_items_received (success or failure) and fires
        sautium_sync_done; a failure is a diag incident."""
        if self._lock.locked():
            logger.debug(f"P2P sync already in progress, skipping {trigger} trigger")
            return

        loop = asyncio.get_event_loop()
        async with self._lock:
            started = datetime.now(timezone.utc)
            logger.info(f"P2P sync starting (trigger={trigger})")
            try:
                stats = await self.run(trigger=trigger)
            except Exception as e:
                logger.error(f"P2P sync failed: {e}", exc_info=True)
                stats = {"error": str(e)}
                if self._diag_record:
                    await loop.run_in_executor(
                        None, self._diag_record, "sync.failed",
                        {"trigger": trigger, "error": str(e)[:500]})
            if stats.get("status") in ("no_identity", "stopping"):
                # No run took place: no sync to record (the guidance trail
                # waits for one before it offers the analysis), nothing for
                # the slice cycles to follow
                return

            items = sum(v for v in stats.values() if isinstance(v, int))
            await loop.run_in_executor(
                None, write_sync_status, self.db_dsn, started, items)
            logger.info(f"P2P sync complete (trigger={trigger}): "
                        f"{items} items, stats={stats}")

        if self._after_run:
            asyncio.create_task(self._after_run())

    # ------------------------------------------------------------- the walk

    async def run(self, progress_cb: Optional[Callable[[str], None]] = None,
                  trigger: str = "auto") -> dict:
        """One walk over every tier. Returns per-category import counts."""

        def _progress(msg):
            logger.info(msg)
            if progress_cb:
                progress_cb(msg)

        # Held while HQPlayer plays on this machine or the quiet hours are
        # on, before the run's first dial (LISTEN-YIELD-1, QUIET-PI-1; the gap
        # set's SQL holds again, _Plan.full): the triggers that come
        # meanwhile merge into this run (run_once's lock), and the deadline
        # counts from its going on
        await load_meter.listening.hold_async(quiet=True)
        if load_meter.listening.closed:
            return {"status": "stopping"}       # let go by the process's stop
        self._run_deadline = time.monotonic() + RUN_MAX_S
        self._run_cache = {}
        self._taking = intake.Intake(self.db_dsn)

        if not self.has_identity():
            if not self._no_identity_said:
                self._no_identity_said = True
                _progress("This node has no identity yet — it asks no peer until its account is made")
            return {"status": "no_identity"}
        self._no_identity_said = False

        if not self._sharing_enabled():
            # Before the gap set and the DHT: off, nothing of the catalogue
            # leaves this node — no inventory, no node-key or artist lookup,
            # no carry; the network-size verdict keeps its last value.
            _progress("P2P sharing is off — this node asks no peer")
            return {"status": "sharing_off"}

        # The gap set is read when a peer first needs it (_Plan), never for a
        # run whose peers all have nothing new for us, and given back at the
        # run's end.
        plan = _Plan(self, _progress)
        try:
            return await self._tiers(plan, _progress, progress_cb)
        finally:
            plan.close()

    async def _tiers(self, plan: "_Plan", _progress, progress_cb) -> dict:
        """The run's tiers, in order (the module's docstring), each peer asked
        about `plan`'s gaps."""
        total_stats: dict = {}

        def _add_stats(synced: dict) -> int:
            items = 0
            for k, v in synced.items():
                if isinstance(v, int):
                    total_stats[k] = total_stats.get(k, 0) + v
                    items += v
            return items

        # Internet-tier discovery starts NOW and overlaps the LAN work: the
        # node-key lookup waits out its whole collection window, and the
        # directory is one HTTPS call — by the time the LAN peers are
        # drained both answers are usually in hand.
        dht_nodes_task = None
        if self.dht and self.dht.is_available:
            dht_nodes_task = asyncio.create_task(self._lookup_nodes_safe())
        directory_task = asyncio.get_event_loop().run_in_executor(
            None, node_hints.fetch, "sync")

        # Manual peers first (an explicit address beats discovery).
        for peer_addr in self.manual_peers:
            _add_stats(await self._sync_from_peer(
                peer_addr, plan, _progress, progress_cb))

        # LAN peers (fast, works behind any NAT)
        if self.lan:
            lan_peers = self.lan.peers
            if lan_peers:
                _progress(f"Found {len(lan_peers)} LAN peers")
                # Richer peers first
                lan_peers_sorted = sorted(
                    lan_peers,
                    key=lambda p: (self.lan.get_peer_info(*p) or {}).get("artists", 0),
                    reverse=True,
                )
                for ip, port in lan_peers_sorted:
                    info = self.lan.get_peer_info(ip, port)
                    artist_count = (info or {}).get("artists", "?")
                    scheme = (info or {}).get("scheme", "https")
                    peer_url = f"{scheme}://{fmt_addr(ip, port)}"
                    _progress(f"LAN peer {peer_url} ({artist_count} artists)...")
                    _add_stats(await self._sync_from_peer(
                        peer_url, plan, _progress, progress_cb, is_lan=True,
                    ))

        # The internet tiers.
        #
        # Flow: nodes on the discovery key and the directory's volunteers,
        # probed concurrently, drained one at a time (each node's inventory
        # answers for the whole library at once); then the residual rare
        # artists through their own keys.
        dht_seen: set[str] = set()       # addresses already considered this run
        skip_dht_addrs: set[str] = set(self._skip_addrs()) if self._skip_addrs else set()
        if skip_dht_addrs:
            logger.debug(f"DHT skip list: {skip_dht_addrs}")

        def _fresh(addrs) -> list[str]:
            """Addresses worth a probe: not us, not a LAN peer, not already
            considered this run, not backing off. A peer noted as having
            nothing new is probed too: its /health says whether what it
            holds changed."""
            out = []
            for ip, port in addrs:
                addr = fmt_addr(ip, port)
                if addr in dht_seen or addr in skip_dht_addrs:
                    continue
                dht_seen.add(addr)
                if self.dead.backing_off(addr):
                    continue
                out.append(addr)
            return out

        async def _drain(reachable) -> None:
            """Ask each reachable peer about what is still missing, one at a
            time: the inventory call does the matching, and the gap set is
            read again only after a peer that imported, so parallel pulls
            would only duplicate."""
            for addr, api in reachable:
                _add_stats(await self._sync_from_peer(
                    addr, plan, _progress, progress_cb, peer_api=api))

        # Tier A: ONE node-key lookup plus the directory's volunteers —
        # awaited whatever is missing, because the reply is also this run's
        # network-size sample: the tail announces follow the verdict, and
        # they serve OTHER nodes.
        nodes = await dht_nodes_task if dht_nodes_task else []
        try:
            volunteers = await directory_task
        except Exception as e:
            logger.warning(f"Directory lookup failed: {e}")
            volunteers = []
        sample = [(ip, port) for ip, port in nodes
                  if fmt_addr(ip, port) not in skip_dht_addrs]
        candidates = _fresh(
            list(nodes) + [(h, p) for h, p, _ in (volunteers or [])])
        reachable = []
        if candidates:
            _progress(f"Probing {len(candidates)} nodes...")
            reachable = await self._probe_candidates(candidates)
        if not reachable:
            # No node answered — a dead DHT, an empty directory, or one
            # whose entries all failed to answer: the master hint is the
            # last tier, validated like any other node. Seeing addresses is
            # not reaching a node.
            hint = await asyncio.get_event_loop().run_in_executor(
                None, master_hint.fetch)
            last = _fresh([hint]) if hint else []
            if last:
                # The hint names an address, never a node: only the master's
                # own key may answer there.
                from desktop.p2p.master_node import MASTER_PUBKEY_HEX
                reachable = await self._probe_candidates(last, MASTER_PUBKEY_HEX)
        await _drain(reachable)
        rare_mode = await self._measure_network(
            len(nodes), sample, node_hints.total("sync"))

        # Tier B: engaged artists still missing analysis — exact keys
        # against the tails peers announce, a rotating slice (the same
        # unfindable names must not be asked for every run while the rest
        # never is). Only once the network is too big for tier A to have
        # listed every holder: below that a per-artist key can only name a
        # node the inventory round already asked.
        if rare_mode and dht_nodes_task is not None and self._sharing_enabled():
            residual = await self.db(rare_search_uuids)
            if residual:
                probe = await self._residual_slice(residual)
                _progress(
                    f"Searching DHT for {len(probe)} of {len(residual)} "
                    f"rare artists..."
                )
                peer_map = await self.dht.lookup_artists_batch(probe)
                found: list[tuple[str, int]] = []
                for peers in peer_map.values():
                    found.extend(peer for peer in peers if peer not in found)
                candidates = _fresh(found)
                if candidates:
                    await _drain(await self._probe_candidates(candidates))
        elif not rare_mode:
            _progress("Rare-artist keys held: the node key still lists "
                      "the whole network")

        # Sync may have enriched artists that now belong in the rare tail
        # (paced — background task, the sync result must not wait for it).
        if total_stats and self.dht:
            tail = await self.db(announce_tail_uuids)
            if tail:
                _progress("Re-announcing the rare-artist tail...")
                asyncio.create_task(self.dht.announce_artists(tail))
            if self._on_enriched_count:
                self._on_enriched_count(len(await self.db(enriched_artist_uuids)))

        total_items = sum(v for v in total_stats.values() if isinstance(v, int))
        _progress(f"P2P sync complete: {total_items} items synced")
        return total_stats

    async def _lookup_nodes_safe(self) -> list[tuple[str, int]]:
        try:
            return await self.dht.lookup_nodes()
        except Exception as e:
            logger.warning(f"DHT node lookup failed: {e}")
            return []

    # ---------------------------------------------------------- peer access

    async def connect_peer(self, peer_addr: str, is_lan: bool = False,
                           expected_pubkey: Optional[str] = None,
                           ) -> Optional[BackendAPIClient]:
        """A working client for a peer, or None. `scheme://host:port` is
        tried as given; a bare `host:port` is HTTPS only — every peer
        surface serves TLS (uvicorn or the master's Caddy front), and only
        TLS can carry the node-key binding peer clients require (the old
        plain-HTTP fallback was a downgrade an on-path impostor could
        force). LAN peers get one retry: the first connection from a fresh
        process can fail on OS-level cold start. Our own address — a DHT
        lookup lists us too — answers with our own key and is never a
        peer.

        A bare address is a discovered one (the DHT, the directory, the
        master hint), and how it answered goes into `self.dead`: a node that
        refused — a 429, a 503, a 402 it could not be paid — is alive and
        busy, never dead; no answer, a timeout, our own key or a channel
        that is not the node /health names is dead. `expected_pubkey`: the
        only key the channel may be (the master hint's address)."""
        loop = asyncio.get_event_loop()
        peer_identity = self._identity()

        async def _healthy(api: BackendAPIClient) -> bool:
            health = await loop.run_in_executor(None, api.get_health)
            if not health:
                return False
            if (peer_identity is not None and api.peer_pubkey
                    and api.peer_pubkey.lower() == peer_identity.pubkey.lower()):
                logger.debug(f"{api.base_url} is this node's own address — skipped")
                return False
            return True

        if "://" in peer_addr:
            api = BackendAPIClient(peer_addr, peer=peer_identity,
                                   expected_pubkey=expected_pubkey, remote=True)
            attempts = 2 if is_lan else 1
            for attempt in range(attempts):
                if await _healthy(api):
                    return api
                if attempt == 0 and is_lan:
                    logger.info(f"  LAN peer {peer_addr} not reachable, retrying in 5s...")
                    await asyncio.sleep(5)
            return None

        api = BackendAPIClient(f"https://{peer_addr}", peer=peer_identity,
                               expected_pubkey=expected_pubkey, remote=True)
        if await _healthy(api):
            self.dead.answered(peer_addr)
            return api
        if api.last_http_error is None:
            self.dead.failed(peer_addr)
        else:
            self.dead.answered(peer_addr)
        return None

    async def _probe_candidates(
        self, addrs: list[str], expected_pubkey: Optional[str] = None,
    ) -> list[tuple[str, BackendAPIClient]]:
        """Health-probe candidates concurrently — sequentially every dead
        address cost its full 5 s timeout, N of them per run — and keep the
        answering ones in the order they came. Draining stays sequential."""
        sem = asyncio.Semaphore(PROBE_CONCURRENCY)

        async def probe(addr: str):
            async with sem:
                api = await self.connect_peer(addr, expected_pubkey=expected_pubkey)
            if api is not None:
                self._note_sighting(api)
            return addr, api

        results = await asyncio.gather(*(probe(a) for a in addrs))
        return [(addr, api) for addr, api in results if api is not None]

    def _note_sighting(self, api: BackendAPIClient) -> None:
        """A peer that answered /health on a verified channel: one capture
        for the network-size ledger (network_size.record_sightings)."""
        parts = urlsplit(api.base_url)
        if api.peer_pubkey and parts.hostname and parts.port:
            self._run_sightings.append(
                (api.peer_pubkey, parts.hostname, parts.port))

    async def _measure_network(
        self, reply_size: int, sample: list[tuple[str, int]],
        directory_total: Optional[int],
    ) -> bool:
        """This run's network-size measurement (desktop/p2p/network_size.py):
        the DHT sample against the ledger of nodes met before, the
        directory's count as a floor. The verdict gates the tail both ways
        — announced and searched — and is persisted so a restart starts
        from it. Returns the rare mode."""
        sightings, self._run_sightings = self._run_sightings, []
        if not sample and directory_total is None:
            return bool(self.dht and self.dht.tail_enabled)

        def _blocking() -> tuple[int, bool]:
            conn = _connect(self.db_dsn)
            try:
                marked = network_size.ledger_size(conn)
                sample_set = {(canon_host(h), int(p)) for h, p in sample}
                known_addr = network_size.known_addresses(conn, sample_set)
                probed = {}
                for pubkey, host, port in sightings:
                    key = (canon_host(host), int(port))
                    if key in sample_set:
                        probed[key] = pubkey.lower()
                # A known node at a new address is a recapture, not a
                # newcomer — matched by key once the probe named it.
                moved = network_size.known_pubkeys(
                    conn, [pk for hp, pk in probed.items()
                           if hp not in known_addr])
                live = known_addr | set(probed)
                recaptured = len(known_addr) + sum(
                    1 for hp, pk in probed.items()
                    if hp not in known_addr and pk in moved)
                network_size.record_sightings(conn, sightings)
                estimate = network_size.estimate(
                    marked, len(live), recaptured,
                    exhaustive=reply_size < network_size.DHT_REPLY_CAP)
                if directory_total is not None:
                    estimate = max(estimate, directory_total)
                with conn.cursor() as cur:
                    cur.execute("SELECT value FROM user_settings WHERE key = %s",
                                ("p2p.rare_mode",))
                    row = cur.fetchone()
                mode = network_size.rare_mode(estimate, bool(row and row[0]))
            finally:
                conn.close()
            write_settings(self.db_dsn, {
                "p2p.network_estimate": estimate,
                "p2p.rare_mode": mode,
            })
            return estimate, mode

        estimate, mode = await asyncio.get_event_loop().run_in_executor(
            None, _blocking)
        if self.dht:
            self.dht.set_tail_enabled(mode)
        logger.info(
            f"Network size: ~{estimate} nodes (DHT sample {len(sample)}, "
            f"directory {directory_total if directory_total is not None else '—'}) "
            f"— rare-artist keys {'on' if mode else 'held'}"
        )
        return mode

    async def _residual_slice(self, residual: list[str]) -> list[str]:
        """The next _DHT_TAIL_PROBE names of the (ordered) residual, from a
        cursor kept in user_settings so it survives restarts and walks the
        whole tail over successive runs."""
        cursor = await self.db(read_setting, "sync.residual_cursor")
        start = int(cursor or 0) % len(residual)
        probe = (residual[start:] + residual[:start])[:_DHT_TAIL_PROBE]
        await self.db(write_settings, {
            "sync.residual_cursor": (start + len(probe)) % len(residual)})
        return probe

    async def _sync_from_peer(
        self,
        peer_addr: str,
        plan: _Plan,
        _progress,
        progress_cb,
        is_lan: bool = False,
        peer_api: Optional[BackendAPIClient] = None,
    ) -> dict:
        """Sync enrichment data from a single peer. Returns stats dict.
        `plan`: the run's gap set (core and bulk — see open_gaps and
        SyncClient.run_sync), read when this peer is the first to need it. `peer_api`: a client the caller already probed —
        skips the probe."""
        if time.monotonic() >= self._run_deadline:
            _progress(f"  the run is past its deadline — {peer_addr} waits for the next one")
            return {"error": "run_deadline"}
        if not self._sharing_enabled():
            # The owner turned sharing off while the run went on: no further
            # peer is asked, and none is carried to.
            _progress(f"  P2P sharing is off — {peer_addr} is not asked")
            return {"error": "sharing_off"}
        if peer_api is None:
            _progress(f"Connecting to {peer_addr}...")
            peer_api = await self.connect_peer(peer_addr, is_lan=is_lan)
            if peer_api:
                self._note_sighting(peer_api)
        if not peer_api:
            _progress(f"  {peer_addr} not reachable, skipping")
            return {"error": "unreachable"}
        # Only the channel names the key, so a banned node is probed like any
        # other — its /health counts towards the network's size — but nothing
        # is pulled from it or carried to it: what it delivers would come on
        # the word of a key this node refuses on every lane of its own.
        if peer_api.peer_pubkey and await self.db(peer_refused, peer_api.peer_pubkey):
            _progress(f"  {peer_addr} is a node banned here, skipping")
            return {"error": "refused"}
        if (peer_api.last_health or {}).get("sharing") is False:
            # Its owner turned sharing off: it answers no inventory, so it is
            # told none of this node's tracks.
            _progress(f"  {peer_addr} does not share, skipping")
            return {"error": "not_sharing"}

        capabilities = capabilities_of(peer_api.last_health)
        cache_key = holdings_key(peer_api)
        closed = await asyncio.get_event_loop().run_in_executor(
            None, self._taking.closed, cache_key[0] or peer_api.base_url)
        if closed:
            _progress(f"  nothing is taken from {peer_addr} in this run: {intake.SAID[closed]}")
            await self._carry_to(peer_addr, peer_api, capabilities, _progress)
            return {"error": closed}
        note = self._empty_peers.get(peer_addr)
        same = False
        if note is not None and note.until > time.time():
            if not await self.hold_for_reads():
                return {"error": "stopping"}
            if not self._sharing_enabled():
                return {"error": "sharing_off"}
            peer_api.session_deadline = min(time.monotonic() + PEER_SESSION_S,
                                            self._run_deadline)
            asked_since = await self.db(gaps_at)
            same = await self._holds_the_same(peer_api, capabilities, note, cache_key, _progress)
            if same is None:
                # No word on what it holds: its note stands, and it is asked
                # next run — not the whole gap set on a busy peer's account
                return {"error": "holdings_unanswered"}
        if same:
            gaps = await self.db(gaps_since, note.since, self.searches_lyrics())
        else:
            gaps = await plan.full()
            if load_meter.listening.closed:
                return {"error": "stopping"}          # let go by the process's stop
            if not self._sharing_enabled():
                return {"error": "sharing_off"}       # turned off while the music held it
            asked_since, note = plan.at, None

        sync_client = None
        stats: dict = {}
        if note is not None and not gaps.total:
            note.since = asked_since
            _progress(f"  {peer_addr} had nothing new for us and holds what it held then; "
                      f"nothing changed here since — not asked")
        else:
            peer_api.session_deadline = min(time.monotonic() + PEER_SESSION_S,
                                            self._run_deadline)
            _progress(f"Syncing from {peer_addr} ({gaps.said()})...")

            sync_client = SyncClient(
                api_client=peer_api,
                db_dsn=self.db_dsn,
                batch_size=500,
                progress_cb=progress_cb,
                holdings_cache=self._holdings_cache,
                run_cache=self._run_cache,
                sharing_enabled=self._sharing_enabled,
                hold=lambda: self._hold_for_music(peer_api),
                searches_lyrics=self.searches_lyrics,
                taking=self._taking,
            )

            try:
                stats = await asyncio.get_event_loop().run_in_executor(
                    None,
                    partial(sync_client.run_sync, gaps),
                )
            except Exception as e:
                logger.error(f"Sync from {peer_addr} failed: {e}")
                _progress(f"  Sync from {peer_addr} failed: {e}")
                return {"error": str(e)}
            if any(isinstance(v, int) and v for v in stats.values()):
                plan.close()
                self._empty_peers.pop(peer_addr, None)
            elif "error" not in stats:
                # Reachable, answered, had nothing for us — asked again only
                # about what changes here from now, while it holds the same:
                # the filter the ask was tested against names it. A full ask
                # starts the note's lapse.
                self._empty_peers[peer_addr] = _EmptyNote(
                    version=sync_client.tested_version, since=asked_since,
                    until=note.until if note is not None else time.time() + EMPTY_PEER_TTL)

        if sync_client is not None:
            capabilities |= sync_client.peer_capabilities
        await self._carry_to(peer_addr, peer_api, capabilities, _progress)
        return stats

    async def _carry_to(self, peer_addr: str, peer_api, capabilities: set, _progress) -> None:
        """Offer a peer this node's own first-hand canon material, whatever
        was asked of it (what it carries is what is new HERE): it answered on
        a verified channel, so it accepts inbound connections, which is what
        makes it a candidate carrier — nobody can pull from a node behind
        CGNAT, so pushing is the only way its analysis ever reaches the
        network. Never fatal to the sync before it. The switch is read again
        — the owner may have turned sharing off during the pull — and before
        every part the push sends."""
        if "carry" in capabilities and self._passing_on():
            try:
                await asyncio.get_event_loop().run_in_executor(
                    None, partial(self._push_to_carrier, peer_api, capabilities, _progress))
            except Exception as e:
                logger.debug(f"Carry offer to {peer_addr} failed: {e}")

    async def _holds_the_same(self, peer_api, capabilities: set, note: _EmptyNote,
                              cache_key: tuple, _progress) -> Optional[bool]:
        """Whether a peer noted as having nothing new still holds what its
        note was tested against; None when it gave no word. Its /health is no
        witness: the version there is what its last holdings request built,
        and a peer nobody asks keeps announcing it. So the peer is asked —
        `/api/sync/holdings` with the note's version, a stub when unchanged,
        which makes it read its own state again; a filter it sends instead is
        cached for the full ask. A note tested against no filter (no filter,
        or the exact inventory a small ask takes) can name nothing, as a peer
        that publishes none: the note's lapse alone bounds it."""
        if "holdings" not in capabilities or note.version is None:
            return True
        payload = await asyncio.get_event_loop().run_in_executor(
            None, peer_api.sync_holdings, note.version)
        if not isinstance(payload, dict) or not isinstance(payload.get("version"), str):
            _progress(f"  {peer_api.base_url} gave no word on its holdings "
                      f"({'refused' if isinstance(payload, dict) else 'no answer'}) — asked next run")
            return None
        if payload.get("unchanged") is True:
            if payload["version"] != note.version:
                return False
            cached = self._holdings_cache.get(cache_key)
            if cached is not None and cached.get("version") == note.version:
                cached["fetched_at"] = time.time()      # SyncClient's ask uses it, unfetched
            return True
        try:
            self._holdings_cache[cache_key] = holdings_filters(payload)
        except (ValueError, KeyError, TypeError) as e:
            _progress(f"  {peer_api.base_url} sent a holdings filter that does not read ({e}) "
                      f"— asked next run")
            return None
        return False

    async def hold_for_reads(self) -> bool:
        """Before a read of this node's gaps: wait while HQPlayer plays on
        this machine or the quiet hours are on (LISTEN-YIELD-1, QUIET-PI-1),
        the run's deadline moved by the wait as `_hold_for_music` moves it.
        False when the process let go of it."""
        began = time.monotonic()
        await load_meter.listening.hold_async(quiet=True)
        self._run_deadline += time.monotonic() - began
        return not load_meter.listening.closed

    def _hold_for_music(self, peer_api) -> None:
        """Executor thread, between two requests to `peer_api`: wait while
        HQPlayer plays on this machine or the quiet hours are on
        (LISTEN-YIELD-1, QUIET-PI-1). The wait is no time of the peer's
        session nor of the run: both deadlines move by it, or a listen longer
        than the session would end every request after it."""
        began = time.monotonic()
        if load_meter.listening.hold(quiet=True):
            waited = time.monotonic() - began
            if peer_api.session_deadline is not None:
                peer_api.session_deadline += waited
            self._run_deadline += waited

    def _carrier_filters(self, peer_api) -> Optional[dict]:
        """A carrier's carry filters as the offer reads them ({"known",
        "held"}, sync_queries.read_carry_filters): what is kept of them while
        fresh, else asked again with the versions kept (an unchanged part is a
        stub). None when it gave no word, or a part that does not read.
        Blocking."""
        key = holdings_key(peer_api)
        kept = self._carry_filters.get(key)
        if kept is not None and all(time.time() - kept[part]["fetched_at"] < HOLDINGS_MAX_AGE_S
                                    for part in ("known", "held")):
            return kept
        answer = peer_api.carry_filters(*(kept[part]["version"] if kept else None
                                          for part in ("known", "held")))
        try:
            fresh = sync_queries.read_carry_filters(answer, kept)
        except (ValueError, KeyError, TypeError):
            return None
        for part in fresh.values():
            part["fetched_at"] = time.time()
        self._carry_filters[key] = fresh
        return fresh

    def _push_to_carrier(self, peer_api, capabilities: set, _progress) -> int:
        """Offer our first-hand canon audio analysis to a reachable peer and
        push whatever it asks for. Blocking — runs in the executor.

        v4: the offer speaks recording MBIDs, the answer speaks the
        CARRIER's track uuids — existing rows only, so its phantom
        catalogue acts as the taste filter and nothing is minted remotely.
        We serve only the wanted uuids we also hold (the pull handlers do
        that naturally), which is exactly the set where the seals'
        track-uuid binding survives re-serve.

        The offer leaves out what the carrier's published carry filters say
        its answer would not name — a track it knows by none of the
        recordings offered, or holds everything of that this node can give —,
        then takes the rarest
        (CARRY-OFFER-1): the carrier's own state, never a memory of what was
        offered it — rebuilt by the carrier when a push lands there, so the
        next round reaches past what it took in the last.
        Read only when this node may have more to offer than one offer takes
        (offer_is_cut). A carrier that speaks no `carry-filters` is offered
        the rarest as they stand; one that gives no readable word on them is
        offered nothing this round. Features of a later method than the
        carrier takes (sync_queries.features_taken) are neither counted in
        its offer nor sent it."""
        features = sync_queries.features_taken(capabilities)
        conn = _connect(self.db_dsn)
        try:
            filters = None
            if ("carry-filters" in capabilities and self._passing_on()
                    and sync_queries.offer_is_cut(conn)):
                filters = self._carrier_filters(peer_api)
                if filters is None:
                    _progress(f"  {peer_api.base_url} gave no readable word on its carry "
                              f"filters — nothing offered it, offered next run")
                    return 0
            candidates = sync_queries.get_pushable_tracks(
                conn, sync_queries.CARRY_MAX_TRACKS,
                filters and {"known": filters["known"]["filter"],
                             "held": filters["held"]["filters"]}, features)
            # rarest first, as the candidates come: an older carrier still
            # reads no further than its cut
            recordings = list(dict.fromkeys(r for c in candidates for r in c["recordings"]))
            if not recordings or not self._passing_on():
                return 0
            answer = peer_api.carry_offer(recordings) or {}
            wanted = answer.get("wanted") or {}
            if not any(wanted.values()):
                return 0

            pushed = 0
            limited = {"waited": False, "stop": False}

            def push(category: str, payload: dict) -> int:
                took = 0
                for part in push_parts(payload):
                    if not self._passing_on():
                        limited["stop"] = True          # turned off: nothing more leaves
                        break
                    answer = peer_api.carry_push(category.replace("_", "-"), part) or {}
                    if answer.get("retry_after") and not limited["waited"]:
                        # The carrier's window is full: wait it out once, as
                        # it says, and send the part again — unless sharing
                        # went off meanwhile.
                        limited["waited"] = True
                        time.sleep(min(int(answer["retry_after"]), 120))
                        if not self._passing_on():
                            limited["stop"] = True
                            break
                        answer = peer_api.carry_push(category.replace("_", "-"), part) or {}
                    if answer.get("retry_after"):
                        limited["stop"] = True          # every further part would be refused
                        break
                    imported = answer.get("imported")
                    took += imported if isinstance(imported, int) else 0
                return took

            for category, batch in (("segments", SEGMENT_PULL_BATCH),
                                    ("audio_features", 500),
                                    ("instruments", 500),
                                    ("track_mbids", 500)):
                uuids = wanted.get(category) or []
                # No own entry in the `authors` map: the carrier never counts
                # the pusher as an author of its push — it witnessed it through
                # the push's introduction. Another author's record riding along
                # (an imported binding of a first-hand track) carries its
                # certificate as in a pull.
                handler = sync_queries.PULL_HANDLERS[category]
                for i in range(0, len(uuids), batch):
                    # A part a POST, between two: held while HQPlayer plays here
                    self._hold_for_music(peer_api)
                    if load_meter.listening.closed:
                        limited["stop"] = True          # the process stops: no further part
                    if limited["stop"]:
                        break
                    payload = handler(conn, uuids[i:i + batch])
                    if category == "audio_features":
                        payload["items"] = [item for item in payload["items"]
                                            if item["analysis_version"] <= features]
                    took = push(category, payload)
                    pushed += took
                    if took:
                        _progress(
                            f"  carried {took} {category} record(s) to peer")

            if pushed:
                logger.info("Push-seeded %d record(s) to a carrier", pushed)
                if filters is not None:
                    # what it holds moved: the next offer asks for that part again
                    filters["held"]["fetched_at"] = 0.0
            return pushed
        finally:
            conn.close()
