"""The MusicBrainz slice cycle — the requester side of the MB dump family, one
implementation for both runtimes.

Until 2026-09-24 only the launcher's P2PManager asked for MB slices, so a
dump-less Docker node had no MB data but what an artist page's click-to-mint
fetched for one artist: its canon could not run, `mb.search_sources` was never
written (remote MB search and click-to-mint had no source), and the Last.fm
history import could not place a scrobble whose artist it had never seen. The
cycle now lives here, like the ListenBrainz one (desktop/p2p/lb_slice_cycle.py),
and each runtime injects its services: the walk's connect, its DHT, the LAN
tier where there is one, and what "hand the facts to the canon" means for it —
the backend's POST /canonicalize from the launcher, the in-process trigger in
the backend itself.

What a run does (`MbSliceCycle.run`):

1. nothing, when this node holds the full dump (it serves, it does not ask);
2. sources (desktop/p2p/slice_sources.py): manual peers, LAN peers, every
   holder of the DHT `mbdump` key, and — when those yield no usable source —
   the Worker directory's `mbslices` / `mbdump` volunteers with the master
   hint LAST (Ф16c); each probed once through the walk's connect, banned
   addresses and keys skipped, REPLICAS BEFORE DUMP NODES, the verified set
   kept between runs until a source fails; a new map is persisted as
   `mb.search_sources` for the backend's request-time consumers and
   announced with NOTIFY sautium_mb_sources;
3. the pending names, drawn at random from everything canon waits on, in
   one form (mb_slice_queries.pending_slice_names) — the owner's files, the
   imported scrobbles, the stubs and the re-asks are one stream, mixed in
   every request, so a request does not tell why this node asks; and, where
   the run has room, the answered names an event has outrun and a reachable
   source holds a later dump of (mb_slice_queries.outdated_names);
4. source by source, batches of PACKET_NAMES through MBSliceClient
   (verified against the original author's key), one request to a source
   every PACKET_GAP at most; a replica's `missing` and outright failures
   carry to the next source; a rate-limited source is waited out once. An
   outdated name rides requests of its own, one for each dump it needs, sent
   only to a source that says it holds that dump or a later one: a replica
   that does comes before the dump node, one that does not is not asked;
5. after an importing run: ANALYZE, then `after_import` (the canon trigger);
   `mb_slice.status` published on every run, an all-clear included;
6. a run that filled its cap and was served asks for the next one at once:
   the stream goes on at that one pace while anything waits, whatever
   waits — an import or a scan makes it longer, never faster. Until
   2026-11-14 a run of the owner's files or the imported scrobbles drained
   at once while the stubs kept the 6-h pace, and the pace told the tier.

Blocking DB work runs in the executor (`psycopg2.connect` blocks the loop for
the whole handshake — see sync_walk).
"""

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Awaitable, Callable, Optional

import psycopg2

from desktop.api_client import PEER_SESSION_S, BackendAPIClient
from desktop.mb_slice_client import MBSliceClient
from desktop.p2p import load_meter, mb_slice_queries
from desktop.p2p.lb_slice_cycle import (clear_status, load_bans, notify, publish_status,
                                        published_newest, read_interval)
from desktop.p2p.slice_sources import SourceFinder
from desktop.p2p.sync_walk import DeadAddresses, write_settings

logger = logging.getLogger(__name__)

PENDING_PER_CYCLE = 200
INTERVAL_DEFAULT_MIN = 360           # mirrors config_manager DEFAULT_CONFIG["mb_slice"]
INTERVAL_KEY = "mb_slice.auto_interval_min"
STATUS_KEY = "mb_slice.status"
SOURCES_KEY = "mb.search_sources"
FIRST_SOURCE_MAX_DELAY = 60          # like the walk: wait for a source, not a clock
FIRST_RUN_DELAY = 120                # let the first sync walk spend the peers' windows first
# The stream's one pace: a request of PACKET_NAMES names to a source every
# PACKET_GAP at most — 25 names a minute, under the quarter of a dump node's
# build budget one requester has (mb_slice_queries.BuildBudget: 30 builds in
# any minute), with room left for a person's click. A larger request, or one
# sent sooner, finds the budget spent and its rest comes back `missing`
# (measured 2026-11-14: 50 names every 120 s had 30 of each built).
PACKET_NAMES = 25
PACKET_GAP = 60.0


def _connect(dsn: str):
    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    return conn


def dump_held(dsn: str):
    """Full dump in THIS node's DB (the loader's marker on our DSN): such a
    node asks for no slice, whether or not it serves yet."""
    conn = _connect(dsn)
    try:
        return mb_slice_queries.dump_held(conn)
    finally:
        conn.close()


def pending_names(dsn: str, limit: int) -> list:
    conn = _connect(dsn)
    try:
        return mb_slice_queries.pending_slice_names(conn, limit=limit)
    finally:
        conn.close()


def outdated_names(dsn: str, says: dict, limit: int) -> tuple:
    """(the answered names an event has outrun and one of the sources answers
    better, each with what its event asks for — mb_slice_queries.outdated_names
    —; source → the dump it answers from). `says`: what each source's /health
    says it is — a version past what MetaBrainz has published is a
    falsification, not news, and anything else is no version."""
    from desktop.p2p import slice_checks
    if limit <= 0 or not any(says.values()):
        return {}, {}
    conn = _connect(dsn)
    try:
        bound = slice_checks.version_bound(conn, "mb")
        holds = {node: v for node, v in says.items() if slice_checks.version_ok(v, bound)}
        return mb_slice_queries.outdated_names(conn, max(holds.values(), default=None), limit), holds
    finally:
        conn.close()


def close_outdated(dsn: str, versions: dict) -> None:
    conn = _connect(dsn)
    try:
        mb_slice_queries.close_outdated(conn, versions)
    finally:
        conn.close()


def _requests(names: list, needs: dict) -> list:
    """[(min_version, batch)] of one source: the pending names in the order
    drawn, then the outdated ones by the dump they need, no two needs in one
    request — none is asked for something later than it needs."""
    lanes: dict = {}
    for n in names:
        lanes.setdefault(needs.get(n), []).append(n)
    return [(need, lane[i:i + PACKET_NAMES])
            for need, lane in sorted(lanes.items(), key=lambda x: x[0] or "")
            for i in range(0, len(lane), PACKET_NAMES)]


def reopened_authors(dsn: str, names: list) -> dict:
    """name → the author whose answer closed it last, for names re-opened: a
    signed zero-match a month old, or an answer that counts for nothing (its
    blob lost a clash, or a rebuild left it out — `void`). They are asked of
    another author's source first: a forger asked first could otherwise keep
    a name unknown by re-signing its absence, or hold it with a blob that
    loses every time."""
    conn = _connect(dsn)
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT name_key, lower(btrim(source_pubkey)) FROM mb_slice_fetches
                            WHERE (matched_ids = 0 OR void) AND name_key = ANY(%s)""",
                        ([mb_slice_queries.name_key(n) for n in names],))
            by_key = dict(cur.fetchall())
        return {n: by_key[mb_slice_queries.name_key(n)] for n in names
                if mb_slice_queries.name_key(n) in by_key}
    finally:
        conn.close()


class MbSliceCycle:
    """One node's MB slice requester. Construct once per process, `bind()` on
    the event loop that will run `dispatch_loop`/`interval_loop`, then
    `request(reason)` from anywhere on that loop."""

    def __init__(
        self,
        db_dsn: str,
        *,
        connect: Callable[[str], Awaitable[Optional[BackendAPIClient]]],
        dead: DeadAddresses,
        after_import: Callable[[], None],
        sharing_enabled: Callable[[], bool],
        has_identity: Callable[[], bool],
        config: Optional[dict] = None,
        dht=None,
        lan=None,
        manual_peers: Optional[list[str]] = None,
        load_bans_fn: Optional[Callable[[], tuple[set, set]]] = None,
        diag_record: Optional[Callable[[str, dict], None]] = None,
        first_source: Optional[Callable[[], Optional[asyncio.Event]]] = None,
    ):
        """
        connect: async (addr) -> BackendAPIClient | None — the walk's
            connect_peer: health, the TLS-pinned key, the own-address guard.
        dead: the walk's record of dead discovered addresses (`walk.dead`).
        after_import: () -> None, executor-safe — hand the freshly imported
            facts to the canon (the launcher's POST /canonicalize, the
            backend's in-process trigger).
        sharing_enabled: the "P2P sharing" switch — off, the cycle asks no
            peer and probes no source, as the walk does.
        has_identity: the walk's has_identity — while this node has no
            identity the cycle probes no source and asks no peer, as the
            walk does not (sync_walk.SyncWalk.has_identity says why).
        config: the `mb_slice` block (fetch / auto_interval_min).
        dht / lan: the runtime's DHTService / LANDiscovery (either None).
        manual_peers: explicit `scheme://host:port` entries, tried first.
        load_bans_fn: () -> (pubkeys, addr uuids); the DB list by default.
        diag_record: (kind, detail) -> None, executor-safe.
        first_source: () -> the walk's first-source event, so the first
            timed run waits for a source.
        """
        self.db_dsn = db_dsn
        self.config = dict(config or {})
        self._sharing_enabled = sharing_enabled
        self._has_identity = has_identity
        self._sources = SourceFinder(
            "MB slice", capability="mbdump", directory=("mbslices", "mbdump"),
            # A node whose owner turned sharing off answers no slice request:
            # it is never told the names.
            usable=lambda h: bool(h.get("mb_dump") or h.get("mb_slices"))
                             and h.get("sharing") is not False,
            connect=connect, dead=dead, dht=dht, lan=lan,
            manual_peers=list(manual_peers or []),
            load_bans=load_bans_fn or (lambda: load_bans(self.db_dsn)),
            addr_uuid=mb_slice_queries.addr_uuid)
        self._after_import = after_import
        self._diag_record = diag_record
        self._first_source = first_source
        self._reasons: set[str] = set()
        self._notify: Optional[asyncio.Event] = None
        self._probe_lock: Optional[asyncio.Lock] = None
        self._next_at: Optional[float] = None
        self._status_cleared = False       # a dump node dropped its row this process
        self._running = False
        self._asked_at: dict[str, float] = {}   # source -> when this node last asked it
        self._says: dict[str, object] = {}      # source -> the dump its /health says it answers from
        self._dumps: set[str] = set()           # the sources that say they hold a dump
        # An outdated name whose answers were refused → what its event asks
        # for, and source → the dump of its refused answer: that source is asked
        # no more about this event, while another is still to be heard on it
        self._refused: dict[str, tuple[str, dict[str, str]]] = {}
        self._dropped: set[str] = set()         # the sources that failed since the last search

    # ------------------------------------------------------------ lifecycle

    def bind(self) -> None:
        self._notify = asyncio.Event()
        self._probe_lock = asyncio.Lock()
        self._running = True
        if self._reasons:
            self._notify.set()

    def stop(self) -> None:
        self._running = False
        if self._notify:
            self._notify.set()

    @property
    def running(self) -> bool:
        return self._running

    @property
    def dht(self):
        return self._sources.dht

    @dht.setter
    def dht(self, dht) -> None:
        """The backend starts its DHT after the cycle exists."""
        self._sources.dht = dht

    # ------------------------------------------------------------- triggers

    def request(self, reason: str) -> None:
        """Queue a run and remember why (loop thread). Concurrent reasons
        merge into the one run the dispatcher starts next."""
        self._reasons.add(reason)
        if self._notify:
            self._notify.set()

    async def dispatch_loop(self) -> None:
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
        """The fallback cadence and the retry path after peer failures, on
        mb_slice.auto_interval_min re-read each cycle. The first run waits for
        a source (the walk's event) and then the first sync walk's head start.
        The deadline of the next timed run is published with every status —
        the latest retry, which the notice names where a retry is all it
        takes (a rate limit, a node that did not answer)."""
        evt = self._first_source() if self._first_source else None
        if evt is not None:
            try:
                await asyncio.wait_for(evt.wait(), timeout=FIRST_SOURCE_MAX_DELAY)
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                return
        self._next_at = time.time() + FIRST_RUN_DELAY
        try:
            await asyncio.sleep(FIRST_RUN_DELAY)
        except asyncio.CancelledError:
            return
        default = int(self.config.get("auto_interval_min", INTERVAL_DEFAULT_MIN))
        loop = asyncio.get_event_loop()
        while self._running:
            interval_min = await loop.run_in_executor(
                None, read_interval, self.db_dsn, default, INTERVAL_KEY)
            if interval_min and interval_min > 0:
                self._next_at = time.time() + interval_min * 60
                # Through the dispatcher like every other trigger: one run at a
                # time, and a trigger during a run is never dropped for it.
                self.request("auto")
                sleep_for = interval_min * 60
            else:
                self._next_at = None
                sleep_for = 300   # disabled — re-check the setting later
            try:
                await asyncio.sleep(sleep_for)
            except asyncio.CancelledError:
                break

    async def run_once(self, trigger: str) -> None:
        """One run — the dispatcher's alone, one at a time: the triggers that
        come during it merge into the one run after it (before 2026-11-14 the
        interval loop ran its own and a trigger meanwhile was dropped)."""
        loop = asyncio.get_event_loop()
        try:
            stats = await self.run(trigger)
            if stats:
                logger.info(f"MB slice run done (trigger={trigger}): {stats}")
        except Exception as e:
            logger.error(f"MB slice cycle failed: {e}", exc_info=True)
            if self._diag_record:
                await loop.run_in_executor(
                    None, self._diag_record, "mb_slice.failed",
                    {"trigger": trigger, "error": str(e)[:500]})

    async def refresh_sources(self) -> None:
        """On-demand source re-probe (the backend NOTIFYs when a remote search
        exhausted every known source — the 'dump node disappeared' moment);
        a full-dump node has nothing to probe."""
        if self._probe_lock.locked() or not self._sharing_enabled() or not self._has_identity():
            return
        async with self._probe_lock:
            loop = asyncio.get_event_loop()
            if await loop.run_in_executor(None, dump_held, self.db_dsn):
                return
            self._sources.forget()
            await self.find_sources()

    # -------------------------------------------------------------- sources

    async def find_sources(self) -> list[tuple[BackendAPIClient, str]]:
        """Reachable slice sources as (client, node_id), REPLICAS FIRST: a
        dump-less peer with mb_slices > 0 re-serves the blobs it verified —
        asking those first spreads the load off the few dump nodes; misses
        fall through to a dump holder. What dump each says it answers from is
        kept for the run (`_says`). A newly probed set is persisted for
        the backend's request-time consumers (remote MB search,
        click-to-mint), each with the node key its channel pinned — what they
        pin it to again; desktop/p2p/slice_sources.py keeps it between runs."""
        sources, probed = await self._sources.find()
        self._says = {node: health.get("mb_dump") or health.get("mb_slices_version")
                      for _api, node, health in sources}
        replicas = [(api, node) for api, node, health in sources if not health.get("mb_dump")]
        dumps = [(api, node) for api, node, health in sources if health.get("mb_dump")]
        self._dumps = {node for _api, node in dumps}
        if probed:
            self._dropped.clear()
            loop = asyncio.get_event_loop()
            await loop.run_in_executor(None, write_settings, self.db_dsn, {
                SOURCES_KEY: [{"url": api.base_url, "kind": "replica", "node": api.peer_pubkey}
                              for api, _ in replicas]
                             + [{"url": api.base_url, "kind": "dump", "node": api.peer_pubkey}
                                for api, _ in dumps]})
            # The backend's mb-sources listener → {"t": "mb"} → the Discovery
            # chip flips live (searching → online/disabled).
            await loop.run_in_executor(None, notify, self.db_dsn, "sautium_mb_sources")
        return replicas + dumps

    # -------------------------------------------------------------- the run

    async def run(self, trigger: str = "auto") -> dict:
        loop = asyncio.get_event_loop()
        if not self.config.get("fetch", True):
            return {}
        if not self._has_identity():
            return {}
        if await loop.run_in_executor(None, dump_held, self.db_dsn):
            # A dump node serves; it has nothing to ask for — and nothing to
            # report: the row from before its load goes, once per process,
            # not on every wake.
            if not self._status_cleared:
                await loop.run_in_executor(None, clear_status, self.db_dsn, STATUS_KEY)
                self._status_cleared = True
            return {}
        if not self._sharing_enabled():
            # A node that does not give does not take: no source is probed
            # and no name leaves; the status says how many wait, and why.
            pending = await loop.run_in_executor(None, pending_names, self.db_dsn, PENDING_PER_CYCLE)
            await self._publish(pending=len(pending), served=0, unserved=len(pending),
                                reason="sharing_off" if pending else "idle", sources=0)
            return {}
        # Source discovery runs BEFORE the pending-names early return: it also
        # persists mb.search_sources for the backend's remote MB search, which
        # a dump-less node needs even when canon has no work (2026-08-10).
        await loop.run_in_executor(None, published_newest, self.db_dsn, "mb")
        peers = await self.find_sources()
        # After the sources (a person's remote search reads them), before the
        # names: held while HQPlayer plays on this machine (LISTEN-YIELD-1)
        await load_meter.listening.hold_async()
        pending = await loop.run_in_executor(None, pending_names, self.db_dsn, PENDING_PER_CYCLE)
        needs, holds = await loop.run_in_executor(
            None, outdated_names, self.db_dsn, self._says, PENDING_PER_CYCLE - len(pending))
        # The first dump the sources hold that the event asks for: a request
        # names a dump, never the day of what happened here
        outdated = {x: min(v for v in holds.values() if v >= need) for x, need in needs.items()}
        for x, need in needs.items():
            if self._refused.get(x, ("",))[0] != need:
                self._refused[x] = need, {}
        refused = {x: self._refused[x][1] for x in needs}
        if not pending and not outdated:
            await self._publish(pending=0, served=0, unserved=0, reason="idle", sources=len(peers))
            return {}
        if not peers:
            logger.info(f"MB slice: {len(pending)} pending names, no source reachable")
            await self._publish(pending=len(pending), served=0, unserved=len(pending),
                                reason="no_sources", sources=0)
            return {}

        names = [*pending, *outdated]
        reopened = await loop.run_in_executor(None, reopened_authors, self.db_dsn, pending)
        logger.info(f"MB slice: {len(pending)} pending names, {len(outdated)} outdated, "
                    f"{len(peers)} source(s) (replicas first)")
        total = {"names": 0, "matched": 0, "rows_inserted": 0}
        waiting: set[str] = set()          # an answer waits for MusicBrainz's word
        heard: dict[str, set[str]] = {}    # source -> the names it answered for
        imported_any = False
        last_client = None
        remaining = list(names)
        reasons: set[str] = set()
        for n, (api, node) in enumerate(peers):
            if not remaining or "sharing_off" in reasons:
                break
            # A re-opened name goes to another author's source while one is
            # left to ask, and the author that closed it is asked last: its
            # answer is no answer before then, from whichever source it comes
            # (a replica re-serving it included).
            last = n == len(peers) - 1
            held_back = [x for x in remaining
                         if not last and reopened.get(x) == str(node).lower()
                         or x in outdated and (outdated[x] > holds.get(node, "") or node in refused[x])]
            asked = [x for x in remaining if x not in held_back]
            avoid = {} if last else {x: reopened[x] for x in asked if x in reopened}
            api.session_deadline = time.monotonic() + PEER_SESSION_S
            client = MBSliceClient(api, db_dsn=self.db_dsn, source_node=node)
            leftovers: list[str] = list(held_back)
            waited = False
            requests = _requests(asked, outdated)
            answered = heard[node] = set()

            def rest(k: int) -> list:
                return [x for _need, b in requests[k:] for x in b]

            for i, (need, batch) in enumerate(requests):
                # Between two batches, each one transaction's import
                await load_meter.listening.hold_async()
                await self._paced(node)
                if not self._sharing_enabled():
                    # Turned off while the run went on: nothing more leaves.
                    reasons.add("sharing_off")
                    leftovers.extend(rest(i))
                    break
                if time.monotonic() >= api.session_deadline:
                    # The source's session is over, not failed: the rest
                    # stays pending for the next source or cycle.
                    leftovers.extend(rest(i))
                    break
                self._asked_at[node] = time.monotonic()
                stats = await self._isolated(client, node, batch, avoid, need)
                if stats is None:
                    reasons.add("error")
                    leftovers.extend(rest(i))
                    break
                if "retry_after" in stats and not waited:
                    # The peer's per-IP window is full — usually our own sync
                    # walk just spent it. Wait that out ONCE per source and
                    # re-ask; parking the batch meant the next timed cycle.
                    wait = min(int(stats.get("retry_after") or 60), 120)
                    logger.info(f"MB slice: {node} rate-limited — re-asking in {wait}s")
                    waited = True
                    await asyncio.sleep(wait)
                    if not self._sharing_enabled():
                        reasons.add("sharing_off")
                    if "sharing_off" in reasons or time.monotonic() >= api.session_deadline:
                        leftovers.extend(rest(i))
                        break
                    self._asked_at[node] = time.monotonic()
                    stats = await self._isolated(client, node, batch, avoid, need)
                    if stats is None:
                        reasons.add("error")
                        leftovers.extend(rest(i))
                        break
                if "error" in stats and time.monotonic() >= api.session_deadline:
                    # The session ended under this batch, not the source.
                    leftovers.extend(rest(i))
                    break
                if "error" in stats:
                    leftovers.extend(batch)
                    if stats.get("refused"):
                        # What the peer says this node did: the evidence in the
                        # node's log (its kind went to support in _isolated);
                        # the peer is asked no more.
                        logger.warning("MB slice: %s refuses this node's requests: %s",
                                       node[:16], stats["refused"])
                        reasons.add("error")
                        self._drop(node)
                        leftovers.extend(rest(i + 1))
                        break
                    if "retry_after" in stats:
                        # Still limited after the wait: every further batch
                        # on this source would 429 too.
                        reasons.add("rate_limited")
                        leftovers.extend(rest(i + 1))
                        break
                    reasons.add("error")
                    self._drop(node)
                    continue
                imported_any = True
                # A dump node has every name it is asked for: one it leaves
                # out is past its build budget, and asked of it again
                late = {*(stats.get("missing") or [])} - {*(stats.get("declined") or {}), *(stats.get("waiting") or [])}
                answered.update(set(batch) - (late if node in self._dumps else set()))
                for k in total:
                    total[k] += stats.get(k, 0)
                leftovers.extend(stats.get("missing") or [])
                for x, version in (stats.get("declined") or {}).items():
                    if x in refused:
                        refused[x][node] = version
                waiting.update(stats.get("waiting") or [])
            if imported_any and last_client is not client:
                if last_client is not None:
                    last_client.close()
                last_client = client
            else:
                client.close()
            remaining = leftovers
        if remaining:
            logger.info(f"MB slice: {len(remaining)} name(s) not served this cycle — they stay pending")
        # What every source said of a name may not take the held answer's place:
        # it is closed for that dump. One a source's answer waits for is asked
        # again, whatever the others said, and so is one that a source has not
        # answered for — of that source alone: a node whose own dump is not so
        # late yet is one, and so is one that failed, until a search is without it.
        closed = {x: max(refused[x].values()) for x in remaining
                  if refused.get(x) and x not in waiting and not self._dropped
                  and all(node in refused[x] or x in heard.get(node, ())
                          for _api, node in peers if node in self._dumps or holds.get(node, "") >= outdated[x])}
        if closed:
            await loop.run_in_executor(None, close_outdated, self.db_dsn, closed)
        for x in needs:
            if x in closed or x not in remaining:
                del self._refused[x]
        if imported_any and last_client is not None:
            await loop.run_in_executor(None, last_client.finalize)
            await loop.run_in_executor(None, self._after_import)
        # The status is about the names that wait for their first answer: an
        # outdated one has its albums here, and waits for a newer word alone
        unserved = sum(x not in outdated for x in remaining)
        await self._publish(
            pending=len(pending), served=len(pending) - unserved, unserved=unserved,
            reason=("sharing_off" if "sharing_off" in reasons
                    else "rate_limited" if "rate_limited" in reasons
                    else "error" if "error" in reasons
                    else "missing" if unserved else "ok"),
            sources=len(peers))
        if len(names) >= PENDING_PER_CYCLE and len(remaining) < len(names):
            # More waits than one run draws: the stream goes on, at its pace.
            self.request("stream")
        return total

    def _drop(self, node: str) -> None:
        """The source failed: out of the runs until the next search finds it."""
        self._sources.drop(node)
        self._dropped.add(node)

    async def _paced(self, node: str) -> None:
        """Wait until this node may ask `node` again: PACKET_GAP after its
        last request there, across runs."""
        wait = self._asked_at.get(node, float("-inf")) + PACKET_GAP - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)

    async def _isolated(self, client: MBSliceClient, node: str, batch: list,
                        avoid: dict, need: Optional[str] = None) -> Optional[dict]:
        """`client.run`, or None when it raised: one source's answer must not
        end the run for the others — the source is skipped for the rest of it."""
        loop = asyncio.get_event_loop()
        try:
            stats = await loop.run_in_executor(None, client.run, batch, avoid, need)
            if stats.get("refused") and self._diag_record:
                # What the peer says this node did, as MBSliceClient validated
                # it: its kind for support (slice_trust.refusal_report).
                from desktop.p2p.slice_trust import refusal_report
                await loop.run_in_executor(None, self._diag_record, "mb_slice.refused",
                                           refusal_report(stats["refused"]))
            return stats
        except Exception as e:
            logger.warning("MB slice: source %s failed (%s) — skipped this run", str(node)[:16], e,
                           exc_info=True)
            self._drop(node)
            return None

    async def _publish(self, *, pending: int, served: int, unserved: int, reason: str,
                       sources: int) -> None:
        """One row, `mb_slice.status`, is the whole of what the UI knows about
        this cycle: how many names canon waits on, how many a peer served,
        why the rest stayed pending and when the timed loop asks again.
        Published on every cycle — an all-clear included — so the condition
        the backend derives from it (`mb_slice.deferred`) ends the moment it
        stops being true."""
        self._status_cleared = False
        state = {
            "pending": pending,
            # the pending set is capped per cycle: at the cap the true
            # backlog is unknown, and the copy says "200+".
            "pending_capped": pending >= PENDING_PER_CYCLE,
            "served": served,
            "unserved": unserved,
            "reason": reason,
            "sources": sources,
            "next_attempt_at": (datetime.fromtimestamp(self._next_at, timezone.utc).isoformat()
                                if self._next_at else None),
        }
        loop = asyncio.get_event_loop()
        try:
            await loop.run_in_executor(None, publish_status, self.db_dsn, STATUS_KEY, state)
        except Exception as e:
            logger.warning(f"MB slice: status publish failed: {e}")
