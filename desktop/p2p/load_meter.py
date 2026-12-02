"""Load meter — headroom and dormancy for this node's own footprint.

The most dangerous attack in the threat inventory is not denial of
service but resource exhaustion as a product-killer: "Sautium makes my PC
lag, I'll disable P2P". So the node's own footprint has a CEILING —
25 % of the machine's CPU on full/standard hardware, 15 % on lite — and
everything discretionary (gate machinery, verification, mining, DHT
sweeps) is priced by how close we are to it (P2P-SYNC-INTEGRITY.md
§ "Defense strategy": `load_mult(headroom)`, "dormant below a load
threshold", "HQP playing = low headroom = expensive").

    cpu_frac  = CPU time of THIS process tree / (wall × cores), EMA ~10 s
    headroom  = clamp(1 − cpu_frac / ceiling, 0, 1) × (½ if playback active)
    dormant   = headroom ≥ 0.5    → the market machinery may sleep

Playback is a priority signal, not a load: when the machine is doing the
thing the product exists for, discretionary work yields. Since 2026-11-28
(LISTEN-YIELD-1) that signal is `listening` below — ONE switch, set by the
party that knows: the backend's PlaybackManager on every status it
publishes, the launcher's `PlaybackLockFollower` from the backend's
advisory lock. It is never sampled and never leased: the meter reads it,
and the background passes wait on it at their item boundaries
(`listening.hold` / `hold_async`). Memory pressure is not folded into
headroom: the memory-heavy jobs (2 GiB verification, mining) already guard
on MemAvailable themselves; the meter exposes it in the snapshot.

Sampling the CPU is periodic by nature (a daemon thread every 2 s);
consumers are event-driven — `subscribe(cb)` fires only when the headroom
band (0.1 steps), the dormant flag or the playback flag changes, the last
at once on the switch's edge. Two consumers ship with this module:
`announce_pace()` (multiplier for the DHT announce chunk pause) and
`mining_hold()` (a reason to pause the identity miner — playback only:
mining is one nice'd core, and letting it pause itself on its own CPU
would oscillate).

A band change is published by the process that runs the meter:
user_settings['p2p.load'] (what a support bundle and the Sync screen's first
paint read) and a NOTIFY on `CHANNEL` that carries the snapshot (`message`),
which the backend passes to the one screen that shows the load. A channel of
its own since 2026-11-24: on sautium_identity, where it was said before,
every band change — one nearly every sample under any activity — woke every
reader of the node's identity and of the Library on every open page.

Shared by the launcher and the Docker backend; psutil when importable
(both requirements list it), `os.times()` otherwise. One meter per
process: `install()` / `current()`; one switch per process: `listening`.
"""

import asyncio
import contextlib
import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Callable, Dict, Optional

from desktop.machine_tier import memory_limit_kib, usable_cores

logger = logging.getLogger(__name__)

CEILING_CPU = {"full": 0.25, "standard": 0.25, "lite": 0.15}
SAMPLE_INTERVAL = 2.0
EMA_ALPHA = 0.3                     # ~10 s memory at 2 s samples
DORMANT_THRESHOLD = 0.5
PLAYBACK_HEADROOM_FACTOR = 0.5
BAND = 0.1
PACE_MAX = 8.0
VERIFY_MIN_HEADROOM = 0.1           # below this the discretionary verifiers (gate R·w, 2 GiB
                                    # identity proof) answer 503 instead of spending — the ceiling wins
CHANNEL = "sautium_load"
# The cross-process form of `listening`: a session advisory lock the backend
# holds while HQPlayer plays here (backup.PlaybackSignal), announced on
# LISTENING_CHANNEL at each edge; a backup child waits on it, a launcher
# follows it (PlaybackLockFollower). A dead backend releases it with its
# session, so no other process can be left believing the music plays.
PLAYBACK_LOCK_KEY = 0x53415554        # "SAUT"
LISTENING_CHANNEL = "sautium_listening"
# What a page says of a pass held on the switch (the owner's words, 2026-11-28;
# the Sync screen's line says the same in app-shell.js)
LISTENING_WAIT = "Waiting while HQPlayer plays · resumes when it stops"

_current: Optional["LoadMeter"] = None


class Listening:
    """Whether HQPlayer plays on this machine — the one switch every reader
    of "the node is playing" reads (LISTEN-YIELD-1, 2026-11-28).

    Set by the parties that know, at the moment they know, each under its
    own source: the backend's PlaybackManager on every status it publishes
    (`node`: its own output HQPlayer here playing, starting a track or
    building for one, or lent to a job that plays through it — the
    benchmark, an AB sitting), the backend's watch of HQPlayer here while
    the node's output is elsewhere (`hqplayer_here`: HQPlayer's own pushed
    PLAYING, whoever drives it — HQP-HERE-1), a launcher's
    PlaybackLockFollower from the backend's advisory lock. The switch is
    their OR. Paused, stopped, gone, or an HQPlayer on another machine is
    not listening.

    A background pass calls `hold()` (a thread) or `await hold_async()` (an
    asyncio task) at its item boundary — between two items, never inside a
    transaction or under a lock — and it returns at once, or when the music
    stops. The wait has no timeout and nothing samples the flag: the falling
    edge is what wakes it. Subscribers (`subscribe`) are called on the
    setter's thread at each edge and must only hand the edge on (set an
    event, start a thread): the setter is the status path of the music."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._active = False
        self._sources: Dict[str, bool] = {}
        self._closed = False
        self._subs: list = []
        self._async: set = set()            # (loop, asyncio.Event) of held tasks
        self._thread = threading.local()    # .at_wait: this thread's (at_wait)

    @property
    def active(self) -> bool:
        return self._active

    @property
    def closed(self) -> bool:
        """The services that hold on the switch are stopping: a pass a hold
        let go for this ends instead of taking its next item."""
        return self._closed

    def set(self, active: bool, source: str = "node") -> bool:
        """`source`'s word on the music, from the party that knows it. True
        when this changed the switch — the OR of every source's word;
        subscribers hear only a change, and two setters on two threads may
        reach them in either order: a subscriber reads `active` for the
        state, the argument is the edge that woke it."""
        with self._cond:
            self._sources[source] = active
            active = any(self._sources.values())
            if active == self._active:
                return False
            self._active = active
            if not active:
                self._cond.notify_all()
                held = list(self._async)
            else:
                held = ()
            subs = list(self._subs)
        self._wake_tasks(held)
        for cb in subs:
            try:
                cb(active)
            except Exception:
                logger.exception("listening subscriber failed")
        return True

    def subscribe(self, cb: Callable[[bool], None]) -> None:
        with self._cond:
            self._subs.append(cb)

    def unsubscribe(self, cb: Callable[[bool], None]) -> None:
        with self._cond:
            if cb in self._subs:
                self._subs.remove(cb)

    def interrupt(self) -> None:
        """A held thread's own stop was set: every held thread looks at its
        `stop` again. Called by whoever sets a stop a held pass passed in."""
        with self._cond:
            self._cond.notify_all()

    def open(self) -> None:
        """The services that hold on the switch start (again, in a launcher
        whose P2P stopped and starts): holds wait from here on."""
        with self._cond:
            self._closed = False

    def close(self) -> None:
        """The services that hold on it stop: no hold waits from here on, so
        every pass reaches its own stop — a pool thread held on the music
        would keep the interpreter's exit waiting for the music's end."""
        with self._cond:
            self._closed = True
            self._cond.notify_all()
            held = list(self._async)
        self._wake_tasks(held)

    def _wake_tasks(self, held) -> None:
        for loop, event in held:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                # Its loop closed with the task still held (a loop stopped
                # without cancelling it): nothing is left there to wake
                with self._cond:
                    self._async.discard((loop, event))

    @contextlib.contextmanager
    def at_wait(self, fn: Callable[[bool], None]):
        """For the block, `fn(True)` before a `hold()` on this thread waits
        and `fn(False)` after it, beside that hold's own `on_wait`: what a
        pass keeps across a seam another party owns — the analysis run's —
        is given back at the wait (MODELS-RUN-1: the sonic pass's decoded
        batch)."""
        fns = self._thread.__dict__.setdefault("at_wait", [])
        fns.append(fn)
        try:
            yield
        finally:
            fns.remove(fn)

    def hold(self, stop: Optional[Callable[[], bool]] = None,
             on_wait: Optional[Callable[[bool], None]] = None) -> bool:
        """Wait while HQPlayer plays here. Returns False at once when it
        does not, True after a wait. `stop()` ends the wait early (its
        setter calls `interrupt()`); `on_wait(True)` runs before the wait
        and `on_wait(False)` after it — a pass's "Waiting while HQPlayer
        plays" — both outside the switch's lock, and so do this thread's
        `at_wait` functions."""
        def clear() -> bool:
            return not self._active or self._closed or (stop is not None and stop())

        with self._cond:
            if clear():
                return False
        told = ([on_wait] if on_wait is not None else []) + list(
            self._thread.__dict__.get("at_wait", ()))
        for fn in told:
            fn(True)
        try:
            with self._cond:
                self._cond.wait_for(clear)
        finally:
            for fn in told:
                fn(False)
        return True

    async def hold_async(self, on_wait: Optional[Callable[[bool], None]] = None,
                         until: Optional[asyncio.Event] = None) -> bool:
        """`hold()` for an asyncio task: the edge reaches the task's own loop
        through call_soon_threadsafe. Cancelling the task ends the wait, and
        so does `until` (a person's request the task serves) being set."""
        loop = asyncio.get_running_loop()

        def clear() -> bool:
            return not self._active or self._closed or (until is not None and until.is_set())

        with self._cond:
            if clear():
                return False
        if on_wait is not None:
            on_wait(True)
        try:
            while True:
                event = asyncio.Event()
                entry = (loop, event)
                with self._cond:
                    # Looked at again after each edge, as hold() does: a pause
                    # and a play again before this task ran is still the music
                    if clear():
                        return True
                    self._async.add(entry)
                try:
                    if until is None:
                        await event.wait()
                    else:
                        waits = [asyncio.ensure_future(event.wait()),
                                 asyncio.ensure_future(until.wait())]
                        try:
                            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
                        finally:
                            for w in waits:
                                w.cancel()
                finally:
                    with self._cond:
                        self._async.discard(entry)
        finally:
            if on_wait is not None:
                on_wait(False)


listening = Listening()


def install(meter: "LoadMeter") -> "LoadMeter":
    global _current
    _current = meter
    return meter


def current() -> Optional["LoadMeter"]:
    return _current


def message(snap: dict, gate: Optional[dict]) -> str:
    """The payload of a band change's NOTIFY on CHANNEL: the meter's snapshot
    and, where this process runs the admission gate's pricer, its snapshot
    (its multipliers move with the load)."""
    return json.dumps({"load": snap, "gate": gate})


def default_profile() -> str:
    """The launcher has no hardware_profile module: lite when the machine
    is small (the hardware-tiers RAM rule), standard otherwise."""
    kib = memory_limit_kib()
    ram_gb = 16.0 if kib is None else kib * 1024 / 1e9
    return "lite" if ram_gb < 12 or usable_cores() < 4 else "standard"


def _tree_cpu_seconds() -> float:
    """CPU seconds consumed by this process and its live children."""
    try:
        import psutil
        proc = psutil.Process()
        total = 0.0
        with proc.oneshot():
            t = proc.cpu_times()
            total += t.user + t.system
        for child in proc.children(recursive=True):
            try:
                t = child.cpu_times()
                total += t.user + t.system
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return total
    except ImportError:
        t = os.times()
        return t.user + t.system + t.children_user + t.children_system


def _mem_available_kib() -> Optional[int]:
    from desktop.p2p.identity_pow import mem_available_kib
    return mem_available_kib()


class LoadMeter:
    def __init__(self, profile: Optional[str] = None, *,
                 listening_switch: Optional[Listening] = None,
                 sample_interval: float = SAMPLE_INTERVAL,
                 cpu_seconds: Callable[[], float] = _tree_cpu_seconds,
                 clock: Callable[[], float] = time.monotonic,
                 cores: Optional[int] = None,
                 mem_available_kib: Callable[[], Optional[int]] = _mem_available_kib):
        self.profile = profile or default_profile()
        self.ceiling = CEILING_CPU.get(self.profile, CEILING_CPU["standard"])
        # The module's switch unless a test hands one in
        self._listening = listening_switch if listening_switch is not None else listening
        self._interval = sample_interval
        self._cpu_seconds = cpu_seconds
        self._clock = clock
        self._cores = cores or usable_cores()
        self._mem_available_kib = mem_available_kib
        self._lock = threading.Lock()
        self._subs: list = []
        self._sample_subs: list = []
        self._stop = threading.Event()
        # The sample thread's one wait: the interval, a stop, or the
        # switch's edge (published at once, not at the next sample)
        self._wake = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_cpu = self._cpu_seconds()
        self._last_t = self._clock()
        self.cpu_frac = 0.0
        self._last_key = None
        self.updated_at = datetime.now(timezone.utc)

    # -- lifecycle -------------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._listening.subscribe(self._on_listening)
        self._thread = threading.Thread(target=self._run, daemon=True, name="load-meter")
        self._thread.start()

    def stop(self) -> None:
        self._listening.unsubscribe(self._on_listening)
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(2.0)

    def _on_listening(self, _active: bool) -> None:
        self._wake.set()

    def _run(self) -> None:
        while True:
            edge = self._wake.wait(self._interval)
            self._wake.clear()
            if self._stop.is_set():
                return
            try:
                if edge:
                    # The switch moved: its subscribers hear it now, on this
                    # thread (they write the snapshot and NOTIFY)
                    self._notify_if_changed()
                else:
                    self.sample()
            except Exception as e:                       # measurement must never take the host down
                logger.debug("load sample failed: %s", e)

    # -- sampling ----------------------------------------------------------------

    def sample(self) -> dict:
        """One measurement step (the thread calls it; tests call it directly)."""
        now = self._clock()
        cpu = self._cpu_seconds()
        dt = now - self._last_t
        if dt > 0:
            inst = max(0.0, (cpu - self._last_cpu) / dt / self._cores)
            self.cpu_frac += EMA_ALPHA * (inst - self.cpu_frac)
        self._last_cpu, self._last_t = cpu, now
        self.updated_at = datetime.now(timezone.utc)
        self._notify_if_changed()
        with self._lock:
            sample_subs = list(self._sample_subs)
        for cb in sample_subs:                       # every sample (integrators), not band changes
            try:
                cb(None)
            except Exception as e:
                logger.debug("load sample subscriber failed: %s", e)
        return self.snapshot()

    # -- state -------------------------------------------------------------------

    @property
    def playback_active(self) -> bool:
        return self._listening.active

    @property
    def headroom(self) -> float:
        h = max(0.0, min(1.0, 1.0 - self.cpu_frac / self.ceiling))
        return h * PLAYBACK_HEADROOM_FACTOR if self.playback_active else h

    @property
    def dormant(self) -> bool:
        return self.headroom >= DORMANT_THRESHOLD

    def announce_pace(self) -> float:
        """Multiplier for the DHT announce chunk pause: 1× when dormant,
        rising to 4× as headroom vanishes, doubled while playing, capped."""
        if self.dormant and not self.playback_active:
            return 1.0
        pace = 1.0 + 3.0 * (1.0 - self.headroom)
        if self.playback_active:
            pace *= 2.0
        return min(pace, PACE_MAX)

    def mining_hold(self) -> Optional[str]:
        return "playback" if self.playback_active else None

    def snapshot(self) -> dict:
        mem = self._mem_available_kib()
        return {
            "profile": self.profile,
            "ceiling": self.ceiling,
            "cpu_frac": round(self.cpu_frac, 4),
            "mem_available_mib": None if mem is None else mem // 1024,
            "playback": self.playback_active,
            "headroom": round(self.headroom, 3),
            "dormant": self.dormant,
            "pace": round(self.announce_pace(), 2),
            "updated_at": self.updated_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }

    # -- subscriptions -----------------------------------------------------------

    def subscribe(self, cb: Callable[[dict], None]) -> None:
        with self._lock:
            self._subs.append(cb)

    def subscribe_samples(self, cb: Callable[[Optional[dict]], None]) -> None:
        """Fires on EVERY sample (for integrators such as the pricer's
        siege term) — unlike subscribe(), which fires on band changes."""
        with self._lock:
            self._sample_subs.append(cb)

    def _notify_if_changed(self) -> None:
        key = (int(self.headroom / BAND + 1e-9), self.dormant, self.playback_active)
        if key == self._last_key:
            return
        self._last_key = key
        snap = self.snapshot()
        with self._lock:
            subs = list(self._subs)
        for cb in subs:
            try:
                cb(snap)
            except Exception as e:
                logger.debug("load subscriber failed: %s", e)


class PlaybackLockFollower:
    """A launcher's `listening`, read off its backend (LISTEN-YIELD-1).

    The backend holds PLAYBACK_LOCK_KEY while HQPlayer plays here and says
    each edge on LISTENING_CHANNEL (backup.PlaybackSignal). `check()` — the
    owner of a LISTEN on that channel calls it at every (re)connect and
    every notification — asks the lock once: free, nothing plays; held, the
    music plays, and this thread waits in `pg_advisory_lock_shared` until
    the backend lets go — or dies, its session taking the lock with it —
    the server waking it. No timer: a connection that fails clears the
    switch (the backend's lock went with the database, or will be read at
    the LISTEN's reconnect, which checks again)."""

    def __init__(self, dsn: str, switch: Optional[Listening] = None) -> None:
        self._dsn = dsn
        self._switch = switch if switch is not None else listening
        self._ask = threading.Event()
        self._stop = threading.Event()
        self._conn = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, daemon=True, name="playback-lock-follower")
        self._thread.start()

    def check(self) -> None:
        self._ask.set()

    def stop(self) -> None:
        self._stop.set()
        self._ask.set()
        conn = self._conn
        if conn is not None:
            try:
                conn.cancel()               # a wait in the server ends at once
            except Exception as e:
                logger.debug("playback lock follower: cancel: %s", e)
        if self._thread is not None:
            self._thread.join(2.0)
            self._thread = None

    def _run(self) -> None:
        import psycopg2
        while True:
            self._ask.wait()
            if self._stop.is_set():
                break
            self._ask.clear()
            try:
                if self._conn is None or self._conn.closed:
                    self._conn = psycopg2.connect(self._dsn)
                    self._conn.autocommit = True
                self._follow(self._conn)
            except psycopg2.Error as e:
                if self._stop.is_set():
                    break
                logger.warning("playback lock follower: %s — read again at the next notification",
                               str(e).strip())
                self._drop()
                self._switch.set(False)
        self._drop()

    def _follow(self, conn) -> None:
        with conn.cursor() as cur:
            while not self._stop.is_set():
                cur.execute("SELECT pg_try_advisory_lock_shared(%s)", (PLAYBACK_LOCK_KEY,))
                if cur.fetchone()[0]:
                    cur.execute("SELECT pg_advisory_unlock_shared(%s)", (PLAYBACK_LOCK_KEY,))
                    self._switch.set(False)
                    return
                self._switch.set(True)
                if self._stop.is_set():
                    return              # a stop's cancel before the wait would be lost
                cur.execute("SELECT pg_advisory_lock_shared(%s)", (PLAYBACK_LOCK_KEY,))
                cur.execute("SELECT pg_advisory_unlock_shared(%s)", (PLAYBACK_LOCK_KEY,))
                # Let go — or taken again since: asked once more

    def _drop(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception as e:
                logger.debug("playback lock follower: close: %s", e)
