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
(`listening.hold` / `hold_async`). Since 2026-12-07 (QUIET-PI-1) the
heavy passes hold on the same switch for a second reason, the quiet hours
(`QuietHours`, one thread that sleeps to the hours' next boundary): the
person sleeps beside the machine. Since 2026-12-12 (LISTEN-YIELD-2) the
background's model passes and the similar artists' rounds hold for a third: the wait
after the music, a person's setting (`set_tail`) — a pause is often a
short one, and on a CPU a pass begun in it costs the music its next
minutes. The meter and every other reader of `active` still read the
music alone. Memory pressure is not folded into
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
import ctypes
import errno
import json
import logging
import os
import selectors
import socket
import sys
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Dict, Optional, Tuple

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
# ...and of one held by the quiet hours (QUIET-PI-1; level C, WORDS-SITTING)
QUIET_WAIT = "Waits for the quiet hours to end at {end}"
# ...and of one held by the wait after the music (LISTEN-YIELD-2; the
# owner's words, 2026-12-12)
TAIL_WAIT = "Waits {minutes} min after HQPlayer stopped · resumes at {end}"
# The hours as the backend resolved them — the person's hours where the
# machine's switch is on, the profile's default where it was never set —
# for a launcher's process, which runs no profile (routers/settings writes
# it at its start and at each change, and says it on QUIET_CHANNEL)
QUIET_SETTING = "quiet.kept"
QUIET_CHANNEL = "sautium_quiet"
# The person's hours moved outside the backend (a life merge): the backend
# resolves them again, and says them on QUIET_CHANNEL — and the wait after
# the music with them
HOURS_CHANNEL = "sautium_hours"


def says_quiet(line: Optional[str]) -> bool:
    """A pass's line says that the quiet hours hold it — the page puts the
    way to them beside such a line."""
    return QUIET_WAIT.partition("{")[0] in (line or "")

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
    event, start a thread): the setter is the status path of the music.

    The quiet hours are the switch's second reason (QUIET-PI-1): a hold
    that passes `quiet=True` — a heavy pass, the list in
    tests/test_quiet_hours.py — waits while they are on too, and goes on at
    their end, which `QuietHours` sets at the moment it comes. `active` and
    its subscribers stay the music's alone.

    The wait after the music is the third (LISTEN-YIELD-2): a hold that
    passes `tail=True` — a background model pass, the similar artists'
    round, never a person's analysis run — waits
    until `set_tail`'s length after the music's last falling edge, a pause
    or a stop; the next play ends it, and its stop begins another. Its end
    is a deadline, not an edge: a held thread waits on the condition with
    that timeout, and a change of the length wakes every hold to read it
    again. A process that never heard the music stop has no wait."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._active = False
        self._sources: Dict[str, bool] = {}
        self._quiet_line: Optional[str] = None     # the quiet hours' wait line while they are on
        self._tail_s = 0.0                  # the wait after the music, seconds (0: none)
        self._tail_tz = None                # the zone its line says the end in (None: the machine's)
        self._stopped_at: Optional[float] = None   # monotonic time of the music's last stop
        self._stopped_wall = 0.0            # ...and the wall's, which its line says the end by
        self._tail_subs: list = []
        self._closed = False
        self._subs: list = []
        self._quiet_subs: list = []
        self._async: set = set()            # (loop, asyncio.Event) of held tasks
        self._thread = threading.local()    # .at_wait: this thread's (at_wait)

    @property
    def active(self) -> bool:
        return self._active

    @property
    def quiet(self) -> bool:
        """The quiet hours are on now."""
        return self._quiet_line is not None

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
                self._stopped_at, self._stopped_wall = time.monotonic(), time.time()
            # Both edges: a wait the music ends goes on, and one held by the
            # quiet hours says the music's line from its start
            self._cond.notify_all()
            held = list(self._async)
            subs = list(self._subs)
        self._wake_tasks(held)
        for cb in subs:
            try:
                cb(active)
            except Exception:
                logger.exception("listening subscriber failed")
        return True

    def set_quiet(self, end: Optional[str]) -> None:
        """The quiet hours begin — `end`, the clock time they end at, as the
        wait line says it — or end (None). Set by `QuietHours` at the
        boundary; quiet subscribers hear each change of the line — an edge,
        or an end moved while the hours last."""
        line = None if end is None else QUIET_WAIT.format(end=end)
        with self._cond:
            if line == self._quiet_line:
                return
            self._quiet_line = line
            self._cond.notify_all()
            held = list(self._async)
            subs = list(self._quiet_subs)
        self._wake_tasks(held)
        for cb in subs:
            try:
                cb(line is not None)
            except Exception:
                logger.exception("quiet hours subscriber failed")

    def set_tail(self, seconds: float, zone: Optional[str] = None) -> None:
        """The wait after the music — `seconds` from its last stop, 0 none
        —, and the zone its line says the end in (the person's, None the
        machine's). Read at once by every hold that waits for it; tail
        subscribers hear a change of the length."""
        tz = _zone(zone)
        with self._cond:
            changed = seconds != self._tail_s
            self._tail_s, self._tail_tz = float(seconds), tz
            self._cond.notify_all()
            subs = list(self._tail_subs) if changed else []
        for cb in subs:
            try:
                cb()
            except Exception:
                logger.exception("wait after the music subscriber failed")

    def subscribe_tail(self, cb: Callable[[], None]) -> None:
        """`cb()` at each change of the wait's length, on the setter's
        thread: it hands the word on."""
        with self._cond:
            self._tail_subs.append(cb)

    def unsubscribe_tail(self, cb: Callable[[], None]) -> None:
        with self._cond:
            if cb in self._tail_subs:
                self._tail_subs.remove(cb)

    def _tail_left(self) -> Optional[float]:
        """Called under the lock. Seconds left of the wait after the music,
        or None: the music plays, never stopped here, or the wait is over or
        none."""
        if self._active or self._stopped_at is None or self._tail_s <= 0:
            return None
        left = self._stopped_at + self._tail_s - time.monotonic()
        return left if left > 0 else None

    def tail_left(self) -> Optional[float]:
        """Seconds until the wait after the music ends, or None while none
        runs — a timeout for a waiter that is not held (the background
        loop's idle wait)."""
        with self._cond:
            return self._tail_left()

    def subscribe(self, cb: Callable[[bool], None]) -> None:
        with self._cond:
            self._subs.append(cb)

    def unsubscribe(self, cb: Callable[[bool], None]) -> None:
        with self._cond:
            if cb in self._subs:
                self._subs.remove(cb)

    def subscribe_quiet(self, cb: Callable[[bool], None]) -> None:
        """`cb(on)` at each change of the quiet hours' line — an edge, or
        their end moved while they last —, on `QuietHours`'s thread: it hands
        the word on, as a music subscriber does."""
        with self._cond:
            self._quiet_subs.append(cb)

    def unsubscribe_quiet(self, cb: Callable[[bool], None]) -> None:
        with self._cond:
            if cb in self._quiet_subs:
                self._quiet_subs.remove(cb)

    def _line(self, quiet: bool, tail: bool = False) -> Optional[str]:
        """Called under the lock. Why a hold of this class waits now — the
        music, the hours, the wait after the music, in that order — or
        None."""
        if self._active:
            return LISTENING_WAIT
        if quiet and self._quiet_line is not None:
            return self._quiet_line
        if not tail or self._tail_left() is None:
            return None
        end = datetime.fromtimestamp(self._stopped_wall + self._tail_s, self._tail_tz)
        return TAIL_WAIT.format(minutes=round(self._tail_s / 60), end=end.strftime("%H:%M"))

    def _deadline(self, tail: bool) -> Optional[float]:
        """Called under the lock. The timeout of a hold's wait: the wait
        after the music's end where the hold keeps it, else none."""
        return self._tail_left() if tail else None

    def holds(self, quiet: bool = False, tail: bool = False) -> bool:
        """A hold of this class would wait now (the switch closed: none)."""
        with self._cond:
            return not self._closed and self._line(quiet, tail) is not None

    def wait_line(self, quiet: bool = False, tail: bool = False) -> Optional[str]:
        """What a pass held by a hold of this class says now, or None."""
        with self._cond:
            return self._line(quiet, tail)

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
             on_wait: Optional[Callable[[bool], None]] = None,
             quiet: bool = False,
             on_line: Optional[Callable[[str], None]] = None,
             tail: bool = False) -> bool:
        """Wait while HQPlayer plays here — and, `quiet`, while the quiet
        hours are on; `tail`, until the wait after the music ends. Returns
        False at once when none holds it, True after a wait. `stop()` ends the wait early (its setter calls
        `interrupt()`); `on_wait(True)` runs before the wait and
        `on_wait(False)` after it, both outside the switch's lock, and so do
        this thread's `at_wait` functions; `on_line(line)` at the wait's
        start and whenever its reason changes during it — the line the pass
        says (LISTENING_WAIT, QUIET_WAIT's, TAIL_WAIT's)."""
        def clear() -> bool:
            return self._closed or (stop is not None and stop()) or self._line(quiet, tail) is None

        with self._cond:
            if clear():
                return False
            line = self._line(quiet, tail)
        told = ([on_wait] if on_wait is not None else []) + list(
            self._thread.__dict__.get("at_wait", ()))
        for fn in told:
            fn(True)
        try:
            while True:
                if on_line is not None:
                    on_line(line)
                with self._cond:
                    said = line
                    # The wait after the music ends at a time, not at an
                    # edge: the wait's one timeout, read again at each wake
                    self._cond.wait_for(lambda: clear() or self._line(quiet, tail) != said,
                                        self._deadline(tail))
                    if clear():
                        break
                    line = self._line(quiet, tail)
        finally:
            for fn in told:
                fn(False)
        return True

    async def hold_async(self, on_wait: Optional[Callable[[bool], None]] = None,
                         until: Optional[asyncio.Event] = None,
                         quiet: bool = False) -> bool:
        """`hold()` for an asyncio task: the edge reaches the task's own loop
        through call_soon_threadsafe. Cancelling the task ends the wait, and
        so does `until` (a person's request the task serves) being set."""
        loop = asyncio.get_running_loop()

        def clear() -> bool:
            return self._closed or (until is not None and until.is_set()) or self._line(quiet) is None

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


def _zone(name: Optional[str]):
    """A window's time zone, or None for the machine's own local time —
    no zone set yet, or one this machine's zone database does not know (a
    name newer than the tzdata installed: the machine's time is then the
    best word for the person's)."""
    if not name:
        return None
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        logger.info("time zone %r unknown on this machine: the window keeps its local time", name)
        return None


class Window:
    """Hours of the day, every day: ``start`` o'clock for ``hours`` hours, in
    the zone ``zone`` (None: the machine's local time) — the night the dumps
    update in (dump_job.NightlyCheck), the quiet hours (QuietHours). A start
    the clocks skip (spring forward) is the moment they skip to; one they
    repeat (fall back) is its first occurrence; the length is elapsed time,
    whatever the clocks do inside it — or, ``ends_by_clock``, the end is an
    hour of the clock as the start is: the quiet hours "end at 08:00" on
    the nights the clocks change too."""

    def __init__(self, start: int, hours: int, zone: Optional[str] = None, *, ends_by_clock: bool = False):
        self.start, self.hours, self.zone = start, hours, zone
        self.ends_by_clock = ends_by_clock
        self._tz = _zone(zone)

    def _local(self, at: float) -> datetime:
        return datetime.fromtimestamp(at, self._tz) if self._tz is not None else datetime.fromtimestamp(at)

    def _hour_on(self, day: date, hour: int) -> float:
        if self._tz is not None:
            return datetime(day.year, day.month, day.day, hour, tzinfo=self._tz).timestamp()
        return time.mktime((day.year, day.month, day.day, hour, 0, 0, 0, 0, -1))

    def _span_on(self, day: date) -> Tuple[float, float]:
        start = self._hour_on(day, self.start)
        if not self.ends_by_clock:
            return start, start + self.hours * 3600
        days, hour = divmod(self.start + self.hours, 24)
        return start, self._hour_on(day + timedelta(days=days), hour)

    def around(self, now: float) -> Tuple[float, float]:
        """(start, end), as epoch seconds, of the window ``now`` is inside,
        else of the next one."""
        today = self._local(now).date()
        spans = [self._span_on(today + timedelta(days=d)) for d in (-1, 0, 1, 2)]
        for s, e in spans:
            if s <= now < e:
                return s, e
        return min((s, e) for s, e in spans if s > now)

    def next_start(self, now: float) -> float:
        """The window's next opening after ``now`` (inside a window: the
        next day's)."""
        start, end = self.around(now)
        return start if start > now else self.around(end)[0]

    def utc_offset_min(self, at: float) -> int:
        """The window's zone's offset from UTC at ``at``, in minutes."""
        if self._tz is not None:
            return int(datetime.fromtimestamp(at, self._tz).utcoffset().total_seconds()) // 60
        return time.localtime(at).tm_gmtoff // 60

    def clock(self, at: float) -> str:
        """``at`` on the window's clock, "08:00"."""
        return self._local(at).strftime("%H:%M")


# The wall clock moved — an NTP step at the boot of a machine whose clock came
# from a file (a Pi with no RTC battery), a laptop's night with its lid
# closed — while a wait to a time of day runs, which counts only the time the
# machine was awake: the waiters read the time again. The system says it:
# on Linux the kernel, at a set of the clock, a resume's included (a timerfd
# armed with TFD_TIMER_CANCEL_ON_SET, the thread "clock-steps"); on Windows
# the power manager's callback at a resume, on macOS IOKit's at a wake (the
# thread "system-wakes"), both heard by a process with no window. A set of the
# clock with no sleep is not heard on those two.
_clock_subs: list = []
_clock_lock = threading.Lock()
_clock_thread: Optional[threading.Thread] = None
_resume_word: Optional[tuple] = None        # what Windows calls back into, kept for the process's life
_TFD_TIMER_ABSTIME, _TFD_TIMER_CANCEL_ON_SET = 1, 2
# How far the wall may move from the monotonic clock, since the waiters last
# read it, before they read it again: the most a wait to a time of day (the
# quiet hours, the dumps' night — a minute's boundaries) lands off its time
# while the sets go one way, as a VM's rate error makes them (sets either way,
# a hand's against the drift, up to twice it).
# A VM's time sync sets its wall every 32-34 s while the monotonic clock
# carries the VM's rate error (B-525, a WSL2 lab: +0.4..0.6 s a set one
# night, +1.4..2.4 s another, none for stretches) — each set no step, their
# sum one once it reaches this; a boot's NTP step, a resume or a hand's set
# is minutes or more
CLOCK_STEP_S = 30.0


class _Timespec(ctypes.Structure):
    _fields_ = [("tv_sec", ctypes.c_long), ("tv_nsec", ctypes.c_long)]


class _Itimerspec(ctypes.Structure):
    _fields_ = [("it_interval", _Timespec), ("it_value", _Timespec)]


def on_clock_step(fn: Callable[[], None]) -> Callable[[], None]:
    """`fn()`, on the watcher's thread or the system's own, whenever the wall
    clock is set or the machine woke; it only hands the word on. Returns the
    call that unsubscribes."""
    global _clock_thread, _resume_word
    with _clock_lock:
        _clock_subs.append(fn)
        if sys.platform == "win32":
            if _resume_word is None:
                _resume_word = _hear_resumes(ctypes.WinDLL("powrprof"), ctypes.WINFUNCTYPE)
        elif _clock_thread is None:
            watch, name = ((_watch_wakes, "system-wakes") if sys.platform == "darwin"
                           else (_watch_clock_steps, "clock-steps"))
            _clock_thread = threading.Thread(target=watch, name=name, daemon=True)
            _clock_thread.start()

    def off() -> None:
        with _clock_lock:
            if fn in _clock_subs:
                _clock_subs.remove(fn)
    return off


def _clock_stepped() -> None:
    with _clock_lock:
        subs = list(_clock_subs)
    for fn in subs:
        try:
            fn()
        except Exception:
            logger.exception("a clock step's subscriber failed")


def _heard_set(read: float, last: float,
               tell: Callable[[], None] = _clock_stepped) -> tuple[float, float]:
    """The kernel said the wall clock was set: the waiters hear it (`tell`)
    when it moved CLOCK_STEP_S or more against the monotonic clock since they
    last read it — `read`, the two's difference then, so the small sets add
    up — and `last`, the difference before this set. Returns (read, last)
    as they stand now."""
    now = time.time() - time.monotonic()
    if abs(now - read) < CLOCK_STEP_S:
        logger.debug("the wall clock was set by %+.3f s, %+.3f s since the waits read it: no step",
                     now - last, now - read)
        return read, now
    if abs(now - last) >= CLOCK_STEP_S:
        logger.info("the wall clock was set by %+.0f s: the waits to a time of day read it again", now - last)
    else:
        logger.debug("the wall clock's sets came to %+.1f s: the waits to a time of day read it again",
                     now - read)
    tell()
    return now, now


def _watch_clock_steps() -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    fd = libc.timerfd_create(time.CLOCK_REALTIME, os.O_CLOEXEC)
    if fd < 0:
        logger.error("no timerfd (%s): a step of the wall clock is not heard",
                     os.strerror(ctypes.get_errno()))
        return
    far = _Itimerspec()
    read = last = time.time() - time.monotonic()
    while True:
        # A moment ten years on, which never comes: a set of the clock
        # cancels the timer, and the read says so
        far.it_value.tv_sec = int(time.time()) + 10 * 365 * 86400
        if libc.timerfd_settime(fd, _TFD_TIMER_ABSTIME | _TFD_TIMER_CANCEL_ON_SET,
                                ctypes.byref(far), None) < 0:
            logger.error("the clock-step timer was not armed (%s): a step of the wall clock is not "
                         "heard", os.strerror(ctypes.get_errno()))
            return
        try:
            os.read(fd, 8)
        except OSError as e:
            if e.errno != errno.ECANCELED:
                raise
        read, last = _heard_set(read, last)


def _woke() -> None:
    logger.info("the machine woke: the waits to a time of day read the clock again")
    _clock_stepped()


_DEVICE_NOTIFY_CALLBACK = 2
_PBT_APMRESUMEAUTOMATIC = 0x12      # sent at every resume, a person there or not


def _hear_resumes(powrprof, functype) -> tuple:
    """Windows: `_woke` at each resume, on a thread of the system's. Returns
    what the system calls into, which the caller keeps."""
    routine = functype(ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p)

    class Subscribe(ctypes.Structure):      # DEVICE_NOTIFY_SUBSCRIBE_PARAMETERS
        _fields_ = [("Callback", routine), ("Context", ctypes.c_void_p)]

    def said(_context, event, _setting):
        if event == _PBT_APMRESUMEAUTOMATIC:
            _woke()
        return 0

    word, handle = Subscribe(routine(said), None), ctypes.c_void_p()
    register = powrprof.PowerRegisterSuspendResumeNotification
    register.argtypes = [ctypes.c_ulong, ctypes.c_void_p, ctypes.c_void_p]
    register.restype = ctypes.c_ulong
    refused = register(_DEVICE_NOTIFY_CALLBACK, ctypes.byref(word), ctypes.byref(handle))
    if refused:
        logger.error("Windows gives no word of its resumes (error %d): a wait to a time of day is "
                     "late by a sleep", refused)
    return word, handle


# IOKit's messages (IOMessage.h). The two before a sleep hold it up to 30 s
# until each process that listens has answered
_CAN_SYSTEM_SLEEP, _SYSTEM_WILL_SLEEP, _SYSTEM_HAS_POWERED_ON = 0xE0000270, 0xE0000280, 0xE0000300


def _watch_wakes(iokit=None, cf=None) -> None:
    """macOS: `_woke` at each wake, on this thread's run loop."""
    frameworks = "/System/Library/Frameworks/{0}.framework/{0}"
    iokit = iokit or ctypes.CDLL(frameworks.format("IOKit"))
    cf = cf or ctypes.CDLL(frameworks.format("CoreFoundation"))
    interest = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p)
    iokit.IORegisterForSystemPower.argtypes = [ctypes.c_void_p, ctypes.c_void_p, interest, ctypes.c_void_p]
    iokit.IORegisterForSystemPower.restype = ctypes.c_uint32
    iokit.IOAllowPowerChange.argtypes = [ctypes.c_uint32, ctypes.c_long]
    iokit.IONotificationPortGetRunLoopSource.argtypes = [ctypes.c_void_p]
    iokit.IONotificationPortGetRunLoopSource.restype = ctypes.c_void_p
    cf.CFRunLoopGetCurrent.restype = ctypes.c_void_p
    cf.CFRunLoopAddSource.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]

    def said(_refcon, _service, message, argument):
        if message in (_CAN_SYSTEM_SLEEP, _SYSTEM_WILL_SLEEP):
            iokit.IOAllowPowerChange(root, argument or 0)
        elif message == _SYSTEM_HAS_POWERED_ON:
            _woke()

    word, port, notifier = interest(said), ctypes.c_void_p(), ctypes.c_uint32()
    root = iokit.IORegisterForSystemPower(None, ctypes.byref(port), word, ctypes.byref(notifier))
    if not root:
        logger.error("macOS gives no word of its wakes: a wait to a time of day is late by a sleep")
        return
    cf.CFRunLoopAddSource(cf.CFRunLoopGetCurrent(), iokit.IONotificationPortGetRunLoopSource(port),
                          ctypes.c_void_p.in_dll(cf, "kCFRunLoopCommonModes"))
    cf.CFRunLoopRun()


class QuietHours:
    """The quiet hours' one thread (QUIET-PI-1): it reads the hours
    (`read`: a Window, or None while they are off), sets the switch's quiet
    reason inside them, and sleeps to their next boundary — the time the
    person chose is the event, as the dumps' night is (NightlyCheck). The
    end's edge wakes every pass held on it (`Listening.set_quiet`); nothing
    samples the clock between. A change of the setting wakes it
    (`changed`), and so does a set of the wall clock or the machine's wake
    (`clock_steps`: the system's word, or a test's for the clock it drives)."""

    # A read that failed (the database restarting) is tried again after
    # this, or at the next change
    RETRY_S = 600.0

    def __init__(self, read: Callable[[], Optional[Window]], switch: Optional[Listening] = None,
                 clock_steps: Callable[[Callable[[], None]], Callable[[], None]] = on_clock_step) -> None:
        self._read = read
        self._switch = switch if switch is not None else listening
        self._clock_steps = clock_steps
        self._wake = threading.Event()
        self._stopped = False
        self._thread: Optional[threading.Thread] = None
        self._off_clock: Optional[Callable[[], None]] = None

    def start(self) -> None:
        """The hours read and set before it returns — a pass started after
        it holds from its first seam —, then the thread to their boundary,
        which a step of the wall clock wakes too."""
        self._stopped = False
        self._off_clock = self._clock_steps(self.changed)
        first = self._look()
        self._thread = threading.Thread(target=self._run, args=(first,), name="quiet-hours", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """No thread keeps the hours' boundary from here on: nothing is held
        for them."""
        self._stopped = True
        if self._off_clock is not None:
            self._off_clock()
            self._off_clock = None
        self._wake.set()
        if self._thread is not None:
            self._thread.join()
            self._thread = None
        self._switch.set_quiet(None)

    def changed(self) -> None:
        """The hours or their switch moved: the thread reads them again."""
        self._wake.set()

    def _run(self, target: Optional[float]) -> None:
        while True:
            self._wake.wait(None if target is None else max(0.0, target - time.time()))
            if self._stopped:
                return
            self._wake.clear()
            target = self._look()

    def _look(self) -> Optional[float]:
        try:
            return self._pass()
        except Exception:
            logger.error("the quiet hours could not be read — read again in %.0f s or at the "
                         "next change", self.RETRY_S, exc_info=True)
            return time.time() + self.RETRY_S

    def _pass(self) -> Optional[float]:
        """The hours now: the switch's reason set or cleared, and the next
        boundary to wake at (None: off, only a change wakes it)."""
        window = self._read()
        if window is None:
            self._switch.set_quiet(None)
            return None
        now = time.time()
        start, end = window.around(now)
        if start <= now:
            self._switch.set_quiet(window.clock(end))
            return end
        self._switch.set_quiet(None)
        return start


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

    def retier(self, profile: str) -> None:
        """The node's profile changed in this process: a launcher's model
        stack attached without a restart (backend/ml_stack.py) — the ceiling
        is the new tier's from the next sample on."""
        with self._lock:
            self.profile = profile
            self.ceiling = CEILING_CPU.get(profile, CEILING_CPU["standard"])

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


class StopWord:
    """A word said once, on any thread, and heard by a wait on sockets beside
    whatever else it waits for. It is kept: the other end of a closed socket
    stays readable, so a wait that begins after the word ends as it begins."""

    def __init__(self) -> None:
        self._heard, self._said = socket.socketpair()

    def say(self) -> None:
        self._said.close()

    def said(self) -> bool:
        return self._said.fileno() < 0

    def fileno(self) -> int:
        return self._heard.fileno()

    def close(self) -> None:
        self._said.close()
        self._heard.close()


class Stopped(Exception):
    """The wait's StopWord was said."""


class LockSession:
    """A session of its own for advisory locks, whose every wait a StopWord
    ends: the server's answer and the word are waited for together. A cancel
    of the statement (PQcancel) cannot be that word: the server drops one that
    reaches it before the statement does, and the wait begins after it, for as
    long as the lock is held (B-650). Each statement is its own transaction."""

    # How long a session ended in the server may take to be gone
    END_MS = 5000

    def __init__(self, dsn: str, word: StopWord, **connect) -> None:
        import psycopg2
        self._dsn, self._word = dsn, word
        self._left_waiting = False
        self._conn = psycopg2.connect(dsn, async_=True, **connect)
        try:
            self._settle(word)
        except BaseException:
            self._conn.close()
            raise
        self.pid = self._conn.info.backend_pid

    def ask(self, statement: str, params=None) -> Optional[tuple]:
        """The statement's first row, or None; Stopped at the word."""
        import psycopg2
        try:
            return self._ask(statement, params, self._word)
        except BaseException as e:
            # All but the server's own answer leaves the statement there: the
            # word, and a Ctrl-C in a backup made by hand
            self._left_waiting = not isinstance(e, psycopg2.Error)
            raise

    def _ask(self, statement: str, params, word: Optional[StopWord]) -> Optional[tuple]:
        cur = self._conn.cursor()
        cur.execute(statement, params)
        self._settle(word)
        return cur.fetchone()

    def _settle(self, word: Optional[StopWord]) -> None:
        """Until what was asked of the server is answered, or `word` said."""
        from psycopg2.extensions import POLL_OK, POLL_READ
        with selectors.DefaultSelector() as sel:
            if word is not None:
                sel.register(word, selectors.EVENT_READ)
            while (state := self._conn.poll()) != POLL_OK:
                # Read anew at each turn: a connect goes from one address to the next
                fd = self._conn.fileno()
                sel.register(fd, selectors.EVENT_READ if state == POLL_READ else selectors.EVENT_WRITE)
                try:
                    ready = sel.select()
                finally:
                    sel.unregister(fd)
                if any(key.fileobj is word for key, _ in ready):
                    raise Stopped()

    def fileno(self) -> int:
        return self._conn.fileno()

    def look(self) -> None:
        """Its socket has something to read while nothing is asked: raises
        psycopg2.Error where that is the session's end."""
        self._conn.poll()

    def close(self, *last: Tuple[str, tuple]) -> None:
        """The session's end, `last` (a statement and its parameters, each)
        said on it before it goes. A session left waiting (ask) is ended in
        the server by another, which says them in its place: a client that
        only goes leaves it waiting there, its locks with it."""
        import psycopg2
        try:
            if self._left_waiting:
                self._end_in_server(last)
            else:
                for statement, params in last:
                    self._ask(statement, params, None)
        except psycopg2.Error as e:
            if self._left_waiting:
                logger.warning("a session that waits for a lock was not ended in the server: %s", str(e).strip())
            else:
                logger.debug("a lock's session went before its last word: %s", str(e).strip())
        finally:
            self._conn.close()

    def _end_in_server(self, last: Tuple[Tuple[str, tuple], ...]) -> None:
        import psycopg2
        conn = psycopg2.connect(self._dsn)
        try:
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute("SELECT pg_terminate_backend(%s, %s)", (self.pid, self.END_MS))
                for statement, params in last:
                    cur.execute(statement, params)
        finally:
            conn.close()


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
        self._stop = StopWord()
        self._session: Optional[LockSession] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, daemon=True, name="playback-lock-follower")
        self._thread.start()

    def check(self) -> None:
        self._ask.set()

    def stop(self) -> None:
        self._stop.say()
        self._ask.set()
        if self._thread is not None:
            self._thread.join(2.0)
            self._thread = None

    def _run(self) -> None:
        import psycopg2
        while True:
            self._ask.wait()
            if self._stop.said():
                break
            self._ask.clear()
            try:
                if self._session is None:
                    self._session = LockSession(self._dsn, self._stop)
                self._follow(self._session)
            except Stopped:
                break
            except psycopg2.Error as e:
                if self._stop.said():
                    break
                logger.warning("playback lock follower: %s — read again at the next notification",
                               str(e).strip())
                self._drop()
                self._switch.set(False)
        self._drop()
        self._stop.close()

    def _follow(self, session: LockSession) -> None:
        while True:
            if session.ask("SELECT pg_try_advisory_lock_shared(%s)", (PLAYBACK_LOCK_KEY,))[0]:
                session.ask("SELECT pg_advisory_unlock_shared(%s)", (PLAYBACK_LOCK_KEY,))
                self._switch.set(False)
                return
            self._switch.set(True)
            session.ask("SELECT pg_advisory_lock_shared(%s)", (PLAYBACK_LOCK_KEY,))
            session.ask("SELECT pg_advisory_unlock_shared(%s)", (PLAYBACK_LOCK_KEY,))
            # Let go — or taken again since: asked once more

    def _drop(self) -> None:
        session, self._session = self._session, None
        if session is not None:
            session.close()
