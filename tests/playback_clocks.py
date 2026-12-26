"""What the playback tests wait on, made events: a fake's server that stops
at once, a wait told of each thing a fake or the node says, the HQPlayer
poller's reads given by the test, and the playback modules' clock moved by
the test.

Why: tests/test_hqp_backend.py and tests/test_roon_coexistence.py spent an
hour between them on the clock — the poller's 1 s between two reads (the
fake's own clock is that read: a playing entry moves one second at each
Status), the 0.5 s `socketserver` takes to notice its stop, sleeps that
showed an absence — and the real time made a family of them fail under the
lab's load. Nothing here shortens a wait by a guess: a wait is an event the
test waits for, a read the test gives, or a clock the test moves.
"""

import collections
import contextlib
import selectors
import struct
import weakref
import socket
import sys
import threading
import time as _time
import types
from typing import Optional

try:
    import fcntl
    import termios
except ImportError:         # Windows: no SIOCOUTQ (_unacked)
    fcntl = termios = None

# Bound now: a test that patches time.monotonic does not reach the waits here
_real_monotonic = _time.monotonic


# -- a server that stops at once ---------------------------------------------------------------

class StopsAtOnce:
    """A `socketserver` mix-in whose `shutdown()` wakes the serving loop.
    `serve_forever` reads its stop only when its `select(0.5)` returns, so
    every fake's close waited out half a second (14 % of
    test_hqp_backend.py's half hour). Here the loop watches a socket pair
    beside the listening socket and the stop is a byte on it."""

    def __init__(self, *args, **kwargs):
        self._stop_r, self._stop_w = socket.socketpair()
        self._served = threading.Event()
        super().__init__(*args, **kwargs)

    def serve_forever(self, poll_interval=None):
        try:
            with selectors.DefaultSelector() as sel:
                sel.register(self, selectors.EVENT_READ)
                sel.register(self._stop_r, selectors.EVENT_READ)
                while True:
                    ready = sel.select()
                    if any(key.fileobj is self._stop_r for key, _ in ready):
                        return
                    self._handle_request_noblock()
                    self.service_actions()
        finally:
            self._served.set()

    def shutdown(self):
        if not self._served.is_set():       # a second stop finds it stopped, as socketserver's does
            self._stop_w.send(b"\0")
            self._served.wait()

    def server_close(self):
        super().server_close()
        self._stop_r.close()
        self._stop_w.close()


# -- waits told of what happens ----------------------------------------------------------------

class Pulse:
    """Beats whenever something a test may be waiting for happened: a
    command reached a fake or was answered, the manager pushed a status, a
    poller ended a pass, a thread a read set off ended. A wait checks its
    condition at each beat.

    The condition is read outside the pulse's lock — a beat comes from
    under a fake's own lock, and a condition takes that lock too."""

    # What no beat tells of (a field of the product set on a thread of its
    # own, the time passing) is still read this often: the pace the helpers
    # polled at before, now the floor and no longer the pace.
    UNTOLD_S = 0.1

    def __init__(self):
        self._cv = threading.Condition()
        self._beats = 0

    def beat(self) -> None:
        with self._cv:
            self._beats += 1
            self._cv.notify_all()

    def wait(self, cond, timeout: float) -> bool:
        deadline = _real_monotonic() + timeout
        while True:
            with self._cv:
                seen = self._beats
            if cond():
                return True
            with self._cv:
                left = deadline - _real_monotonic()
                if left <= 0:
                    return False
                if self._beats == seen:
                    self._cv.wait(min(left, self.UNTOLD_S))


pulse = Pulse()


# -- the poller's reads, given by the test -----------------------------------------------------

class StepEvent:
    """The HQPlayer poller's wake (`HqpBackend._wake`, a threading.Event to
    the poller) as the test's handle on its reads. Untouched it is the
    Event: the poller reads every `_poll_interval`. Held (`hold`), the
    poller reads only when it is woken — by the product's own `poke`, or by
    the test's `read` — and each read is one whole pass: `read` returns
    once the poller is back at its wait."""

    def __init__(self, clock=None):
        self._cv = threading.Condition()
        self._flag = False
        self._held = 0
        self._clock = clock
        self.idle = False       # the poller is at its wait
        self.passes = 0         # passes ended (waits entered)
        # When the wait it is in runs out, by the clock it reads (None: a
        # wait with no timeout) — what World.until moves the clock to
        self.deadline = None

    # the Event the poller knows
    def set(self) -> None:
        with self._cv:
            self._flag = True
            self._cv.notify_all()
        pulse.beat()

    def clear(self) -> None:
        with self._cv:
            self._flag = False

    def is_set(self) -> bool:
        return self._flag

    def wait(self, timeout=None) -> bool:
        with self._cv:
            self.idle = True
            self.passes += 1
            self._cv.notify_all()
            pulse.beat()        # a pass ended: told once `idle` says so (the pulse's lock is a leaf)
            deadline = None if timeout is None else _real_monotonic() + timeout
            self.deadline = None if timeout is None or self._clock is None else self._clock.monotonic() + timeout
            while not self._flag:
                if self._held or deadline is None:
                    self._cv.wait()
                else:
                    left = deadline - _real_monotonic()
                    if left <= 0:
                        break
                    self._cv.wait(left)
            self.idle = False
            self.deadline = None
        pulse.beat()
        with self._cv:
            return self._flag

    # the test's side
    def hold(self, timeout: float = 30.0) -> None:
        """No read by the interval from here on; returns with the poller at
        its wait (a pass under way is let end)."""
        with self._cv:
            self._held += 1
            self._cv.notify_all()
            if not self._cv.wait_for(self.at_rest, timeout):
                self._held -= 1
                raise AssertionError("the poller did not come to rest")

    def release(self) -> None:
        with self._cv:
            self._held -= 1
            self._cv.notify_all()

    def at_rest(self) -> bool:
        # A wait whose time has come by the clock is waking (by the wall, if
        # the driver did not wake it): work, never rest
        # (a held poller waits for the test's read alone: no time of its own comes)
        overdue = (not self._held and self.deadline is not None and self._clock is not None
                   and self._clock.monotonic() >= self.deadline)
        return self.idle and not self._flag and not overdue

    def wake_if_due(self, now: float) -> None:
        """Woken if it waits its interval out, unheld, and the time came."""
        with self._cv:
            if not (self.idle and not self._flag and not self._held
                    and self.deadline is not None and self.deadline <= now):
                return
            self._flag = True
            self._cv.notify_all()
        pulse.beat()

    def due(self):
        """When its interval runs out by the clock, while it waits it out
        unheld; else None (held: only the test's reads wake it)."""
        with self._cv:
            return self.deadline if self.idle and not self._flag and not self._held else None

    def rest(self, timeout: float = 30.0) -> None:
        """The poller is at its wait, no pass of it under way or asked for
        (the node pokes it itself: a start's end, the meter's sound)."""
        with self._cv:
            if not self._cv.wait_for(self.at_rest, timeout):
                raise AssertionError("the poller did not come to rest")

    def read(self, timeout: float = 30.0) -> None:
        """One pass of the poller, whole."""
        with self._cv:
            if not self._cv.wait_for(self.at_rest, timeout):
                raise AssertionError("the poller did not come to rest")
            before = self.passes
            self._flag = True
            self._cv.notify_all()
            if not self._cv.wait_for(lambda: self.passes > before and self.idle and not self._flag, timeout):
                raise AssertionError("the poller's read did not end")


class Reactions:
    """The threads started in the test, so a test that gives reads can
    wait for what a read set off (a re-mirror, a start after a build: each
    a thread of its own in the product) before it gives the next or says
    nothing came of it. `threading.Thread.start` is wrapped for the test
    (install/uninstall), a thread's end beats the pulse.

    Not waited for: a fake's own threads (named `fake-…`) and its
    connections' handlers, which live as long as the connection; a timer
    (asleep until its time); and the product's threads that live on by
    design, named in `LIVES_ON`: the pollers, the log's follower, the
    meter's reader, the media proxy's fetch worker, and the wait for an
    answer HQPlayer owes (it ends when the fake answers)."""

    LIVES_ON = ("fake-", "process_request_thread", "hqp-log-follow", "hqp-status-poller", "hqp-meter",
                "preview-fetch", "hqp-owed", "media-proxy")

    # Live on for World.reads, but are work to World.until unless they rest
    # on its clock: a thread that waits for an answer the fake owes and acts
    # on it once it comes; the follower of HQPlayer's log, which reads the
    # file at each tick and wakes the poller on a refusal; the media proxy's
    # fetch worker. Not the meter's reader: its idle wait is the module
    # singleton's own Condition, made before any test — its work is read off
    # its own flags (MeterReader) and its reads counted (MeterLedger)
    COUNTED_BY_THE_DRIVER = ("hqp-owed", "hqp-log-follow", "preview-fetch")

    def __init__(self):
        self._lock = threading.Lock()
        self._live: dict = {}       # thread -> whether the test itself made it
        self._owed: set = set()     # COUNTED_BY_THE_DRIVER threads alive
        # Threads whose run has returned and that the interpreter has not yet
        # stopped: still in threading.enumerate(), so still live to a test
        self._ending: set = set()

    def install(self, monkeypatch) -> None:
        reactions, start = self, threading.Thread.start

        def started(thread):
            if any(n in thread.name for n in self.COUNTED_BY_THE_DRIVER):
                run = thread.run

                def ran_owed():
                    try:
                        run()
                    finally:
                        with reactions._lock:
                            reactions._owed.discard(thread)
                        pulse.beat()
                thread.run = ran_owed
                with reactions._lock:
                    reactions._owed.add(thread)
                pulse.beat()
            elif not isinstance(thread, threading.Timer) and not any(n in thread.name for n in self.LIVES_ON):
                run = thread.run

                def ran():
                    try:
                        run()
                    finally:
                        with reactions._lock:
                            if reactions._live.pop(thread, None) is not None:
                                reactions._ending.add(thread)
                        pulse.beat()
                thread.run = ran
                # Whose it is by where it is started, not by what it runs: a
                # test may start a product call, the product a callable a
                # test put in its place
                by = sys._getframe(1).f_globals.get("__name__", "")
                with reactions._lock:
                    reactions._live[thread] = by.startswith("test_")
                pulse.beat()
            return start(thread)
        monkeypatch.setattr(threading.Thread, "start", started)

    def owed(self) -> list:
        with self._lock:
            return list(self._owed)

    def live(self, but=(), *, the_nodes: bool = False) -> list:
        """`the_nodes`: only the threads the product started (none a test
        module started itself)."""
        with self._lock:
            self._ending = {t for t in self._ending if t.is_alive()}
            ending = [t for t in self._ending if not any(part in t.name for part in but)]
            return [t for t, made_here in self._live.items()
                    if not any(part in t.name for part in but) and not (the_nodes and made_here)] + ending

    def ended(self, timeout: float = 10.0, *, but=()) -> None:
        """Every thread started in the test has ended — or the test fails
        naming the ones that have not: a read whose reaction never ends is
        not one to step past. `but`: names the test keeps waiting by design.

        A thread started from a test module is never waited for: it fails
        the read at once. Waited for, a thread that holds something for a time
        of its own (a mutation kept open for 8 s) had every read given only
        after it let go — the test then read nothing of what it was about.
        The test parks it (World.parked) or joins it first."""
        with self._lock:
            own = sorted(t.name for t, made_here in self._live.items()
                         if made_here and not any(part in t.name for part in but))
        if own:
            raise AssertionError("a thread the test started runs beside the reads — park it "
                                 "(world.parked) or join it first: " + ", ".join(own))
        if not pulse.wait(lambda: not self.live(but), timeout):
            raise AssertionError("still running after a read: " + ", ".join(sorted(t.name for t in self.live(but))))


# -- the playback modules' clock, moved by the test --------------------------------------------

class JumpClock:
    """`time` to the modules it is put into: the real clock plus what the
    test jumped. `time()` and `monotonic()` move together — unless a jump
    says the monotonic clock ran slow over it (a VM's rate error, B-285 O1);
    everything else is the real module's. A window the product measures (an attempt's
    watch, an advance's deadline, a build limit) is passed by a jump of its
    own length — read by the product's own comparison, never shortened.

    A jump does not wake a sleeper: a thread already in `wait(t)` wakes at
    its real `t` and reads the jumped time then. The poller is woken by a
    read the test gives; `woken` names what else a jump notifies."""

    def __init__(self, steady_wall: bool = False):
        self._lock = threading.Lock()
        self._ahead = 0.0           # the monotonic clock's
        self._wall_ahead = 0.0
        # A wall of its own, for a test that makes the wall's sets itself: the
        # real wall at its making, run on by the monotonic clock — the lab
        # VM's time sync (B-261: a set of a second and more every ~34 s on a
        # crowded lab) never reaches it
        self._wall_base = _time.time() - _time.monotonic() if steady_wall else None
        self.woken: list = []       # callables a jump calls: a fake's silence that ends by the clock
        # ...and those it calls first, before what was set for later runs: a
        # fake told its silence is over before a later() asks it something
        self.told_first: list = []
        self._due: list = []        # [when by this clock, what to run, its real timer]: later()
        self.running = 0            # later() callbacks running now: work to World.busy

    def __getattr__(self, name):
        return getattr(_time, name)

    # Read through the module at each call: a test that patches time.time
    # itself still decides it (a steady wall reads the monotonic clock alone)
    def time(self) -> float:
        if self._wall_base is not None:
            return self._wall_base + _time.monotonic() + self._wall_ahead
        return _time.time() + self._wall_ahead

    def monotonic(self) -> float:
        return _time.monotonic() + self._ahead

    def jump(self, seconds: float, *, monotonic: Optional[float] = None) -> None:
        """`seconds` on — by the wall clock; the monotonic clock as far, or
        `monotonic` where it ran slow meanwhile: a VM's monotonic clock
        carries its rate error (WSL2 after the host slept: 4.9 % slow),
        which its time sync corrects on the wall alone."""
        mono = seconds if monotonic is None else monotonic
        assert 0 <= mono <= seconds, "the clock only moves on, the monotonic one no faster than the wall"
        with self._lock:
            self._ahead += mono
            self._wall_ahead += seconds
            now = self.monotonic()
            due = sorted((e for e in self._due if e[0] <= now), key=lambda e: e[0])
            # What is still to come is that much nearer by the wall too: a
            # test that jumps part of the way and waits out the rest
            for entry in self._due:
                if entry not in due:
                    entry[2].cancel()
                    self._arm(entry, entry[0] - now)
        for tell in list(self.told_first):
            tell()
        for entry in due:
            self._run(entry)
        for wake in list(self.woken):
            wake()
        pulse.beat()

    def later(self, seconds: float, fn):
        """`fn` runs once, `seconds` on by this clock: by a real timer where
        the test waits the time out, or at the jump that passes its time —
        on the jumping thread, before the jump returns, so the read a test
        gives next finds it done. Returns its cancel. What a fake does by
        itself after a time (Roon's Stop five seconds after its Pause) is
        set this way."""
        entry = [self.monotonic() + seconds, fn, None]
        with self._lock:
            self._arm(entry, seconds)
            self._due.append(entry)
        return lambda: self._take(entry)

    def _arm(self, entry, seconds: float) -> None:
        """Called under the lock. A timer a jump replaced runs nothing: only
        the entry's own does — its own before it starts."""
        timer = entry[2] = threading.Timer(seconds, lambda: entry[2] is timer and self._run(entry))
        timer.daemon = True
        timer.start()

    def close(self) -> None:
        """The test is over: what was set for later never comes (Roon's
        Stop on a socket the next test's fake no longer holds)."""
        with self._lock:
            due, self._due = self._due, []
        for entry in due:
            entry[2].cancel()

    def due(self):
        """When the earliest thing set for later comes, by this clock; or None."""
        with self._lock:
            return min((e[0] for e in self._due), default=None)

    def _take(self, entry, *, to_run: bool = False) -> bool:
        with self._lock:
            if entry not in self._due:
                return False
            self._due.remove(entry)
            if to_run:
                self.running += 1       # in one of the two ledgers at every moment
        entry[2].cancel()
        return True

    def _run(self, entry) -> None:
        if self._take(entry, to_run=True):
            try:
                entry[1]()
            finally:
                with self._lock:
                    self.running -= 1
                pulse.beat()

    def install(self, monkeypatch, *modules) -> None:
        for module in modules:
            assert isinstance(getattr(module, "time", None), types.ModuleType) or isinstance(
                getattr(module, "time", None), JumpClock), f"{module.__name__} has no `time` module to stand in for"
            monkeypatch.setattr(module, "time", self)


# The modules whose `time` a test's jump clock stands in for (wire).
# `manager` is not among them: it reads no clock of its own — its Conditions
# and Events wait on the test's clock through wire's `threading`.
JUMPED = ("hqplayer_client", "playback.base", "playback.dlna_backend", "playback.hqp_backend",
          "playback.hqp_diagnostics", "playback.hqp_link", "playback.hqp_meter")
# ...and with the one the A/B test's virtual clock stands in for (virtual)
CLOCKED = JUMPED + ("playback.hqp_ab",)


def clock_escapes(source: str) -> list:
    """Where a module's source would keep the real clock under a clock
    that stands in for its `time`: a name imported FROM `time`, `time`
    imported under another name, and `time.time` / `time.monotonic` taken
    as a value instead of called (a dataclass field's default_factory bound
    it at class definition). Those two readings are all a jump moves: the
    module's other clocks (`perf_counter`, the `*_ns` ones, `datetime.now`)
    stay the wall's and are not looked for."""
    import ast
    tree = ast.parse(source)
    called = {id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
    found = [f"line {node.lineno}: from time import {alias.name}" for node in ast.walk(tree)
             if isinstance(node, ast.ImportFrom) and node.module == "time" for alias in node.names]
    found += [f"line {node.lineno}: import time as {alias.asname}" for node in ast.walk(tree)
              if isinstance(node, ast.Import) for alias in node.names if alias.name == "time" and alias.asname]
    found += [f"line {node.lineno}: time.{node.attr} taken, not called" for node in ast.walk(tree)
              if isinstance(node, ast.Attribute) and node.attr in ("time", "monotonic")
              and isinstance(node.value, ast.Name) and node.value.id == "time" and id(node) not in called]
    return found


# -- one test's world ---------------------------------------------------------------------------

class World:
    """What `wire` gives a test: the clock its playback modules read, the
    pollers of the HQPlayer backends made in it, and the threads started in
    it. `reads(n)` is n seconds of a playing HQPlayer as the node meets
    them — the clock a second on, one whole pass of each poller, what the
    pass set off ended — with no second waited. Not for a test that keeps a
    thread of its own waiting (behind a gate, for a stream): the reads wait
    for every thread started in the test to end."""

    # Passes the node may ask of itself in a row before a rest is given up:
    # a start asks for one, a re-mirror for one or two — a loop asks forever,
    # and that is the node's bug, never the test's to wait out (B-186)
    RESTLESS = 50
    _RESTLESS_SAID = ("the node does not come to rest: {n} times over, what a pass set off asked for the next "
                      "pass — it reads HQPlayer in a loop of its own, a bug of the node's (B-186)")

    # What `until` waits for at most, of the real clock, while a step it
    # gave is made of: a hang is a red that names who was not at rest
    REST_S = 30.0

    def __init__(self, clock: JumpClock, reactions: Reactions):
        self.clock, self.reactions = clock, reactions
        self._wakes: list = []      # (backend, its StepEvent), as made
        # Names (parts) of threads the test keeps waiting by design — a tap
        # behind an answer HQPlayer owes: the reads go on beside them
        self.parked: set = set()
        # False: the test's waits move no clock — the world of a test whose
        # product modules read the wall (the benchmark's run)
        self.driven = True
        # What else has a say in rest and in what comes next: a meter port, the
        # meter's reader (busy(), and optionally due(), fire(), step())
        self.parts: list = []
        self.meter = MeterLedger()
        self.parts.append(self.meter)
        self.parts.append(MeterReader())
        # The node's threads waiting on the clock (Rest): a socket's answer
        # with its limit, a Condition or an Event of the playback modules
        self._rests_lock = threading.Lock()
        self._rests: set = set()
        # The driver's last steps, said when a wait ends unmet (wait)
        self.trace = collections.deque(maxlen=40)

    def rest_begins(self, rest: "Rest") -> None:
        with self._rests_lock:
            self._rests.add(rest)
        pulse.beat()

    def rest_ends(self, rest: "Rest") -> None:
        with self._rests_lock:
            self._rests.discard(rest)
        pulse.beat()

    def _resting(self) -> set:
        """The threads at rest on the clock now."""
        with self._rests_lock:
            rests = list(self._rests)
        return {r.thread for r in rests if r.rests()}

    def pollers(self) -> list:
        """The wakes of the backends whose poller runs."""
        return [wake for backend, wake in self._wakes
                if getattr(backend, "_running", False) and backend._thread is not None and backend._thread.is_alive()]

    @contextlib.contextmanager
    def stepping(self):
        """The pollers read only when given a read (or woken by the node
        itself), from here to the block's end."""
        held = []
        try:
            for wake in self.pollers():
                wake.hold()
                held.append(wake)
            yield self
        finally:
            for wake in held:
                wake.release()

    def rest(self) -> None:
        """What was read is made of: what the passes set off has ended and
        each poller is back at its wait, both at once — a thread's end may
        poke the poller (a start's does), and that pass may start a thread.
        For a test that waited reads out in real time (a silence, a
        client's timeout) and goes on only once the node did what it does
        about them; `reads` rests so before each jump and before it
        returns."""
        with self.stepping():
            self._rest()

    def _rest(self) -> None:
        for _ in range(self.RESTLESS):
            self.reactions.ended(but=self.parked)
            for wake in self.pollers():
                wake.rest()
            # Both at once: no thread running, and no pass made since the
            # pollers were counted (a pass poked in between may have started one)
            passes = [(wake, wake.passes) for wake in self.pollers()]
            if not self.reactions.live(self.parked) and all(
                    wake.at_rest() and wake.passes == n for wake, n in passes):
                return
        raise AssertionError(self._RESTLESS_SAID.format(n=self.RESTLESS))

    def settle(self, wait: float = 5.0) -> None:
        """A test's end, its backends still up (the fixture that made one,
        before its shutdown): the node comes to rest, or the test that met it
        fails — whatever it was about, its assertions all held (B-186's loop
        asked HQPlayer 1 378 times a second under a test that passed). Only
        the passes are judged: a thread of the node's the test leaves
        waiting — behind a gate, through a build — asks nothing, and is
        given `wait` seconds to end, not counted against the node; one the
        test started itself is not waited for."""
        with self.stepping():
            for _ in range(self.RESTLESS):
                passes = [(wake, wake.passes) for wake in self.pollers()]
                pulse.wait(lambda: not self.reactions.live(self.parked, the_nodes=True), wait)
                for wake in self.pollers():
                    wake.rest()
                if all(wake.at_rest() and wake.passes == n for wake, n in passes):
                    return
        raise AssertionError(self._RESTLESS_SAID.format(n=self.RESTLESS))

    def reads(self, n: int = 1, *, seconds: float = 1.0) -> None:
        assert self.pollers(), "no poller runs: nothing reads HQPlayer"
        with self.stepping():
            for _ in range(n):
                # What is under way ends first — a start's thread, a
                # re-mirror, a pass the node asked for: the clock moved
                # under it would count seconds of its milliseconds
                self._rest()
                self._jump(seconds)
                for wake in self.pollers():
                    wake.read()
                self._rest()

    def _jump(self, seconds: float) -> None:
        """The clock `seconds` on — in steps no longer than a part allows (a
        meter port's frame: the frames' runs keep their spacing), each made
        of before the next."""
        left = seconds
        while left > 0:
            step = self._step()
            d = left if step is None else min(step, left)
            self.clock.jump(d)
            self._wake_overdue()
            left -= d
            if step is not None:
                if not pulse.wait(lambda: not self._parts_busy(), self.REST_S):
                    raise AssertionError("not at rest after a step of the clock: " + "; ".join(self._parts_busy()))

    # -- the clock moved by the test's waits ---------------------------------------------------

    def _all_parts(self) -> list:
        parts = [f for f in FAKES if getattr(f, "world", None) is self] + list(self.parts)
        st = _active_stage()
        if st is not None:
            parts.append(st)
        return parts

    def _parts_busy(self) -> list:
        words = []
        for part in self._all_parts():
            said = part.busy()
            if said:
                words += said if isinstance(said, list) else [said]
        return words

    def _step(self):
        steps = [st for part in self._all_parts() if (st := getattr(part, "step", lambda: None)()) is not None]
        return min(steps, default=None)

    def busy(self) -> list:
        """What is not at rest, in words; empty at rest. Read off the ledger
        alone — what each party says of itself as it goes to its wait and as
        it leaves it — never off how a thread looks."""
        pollers = self._pollers_by_thread()
        passes = [(wake, wake.passes) for wake in pollers.values()]
        resting = self._resting()
        # Parked threads too: `parked` lets the test's own reads go on beside
        # them (Reactions.ended), it never makes their work rest
        words = [f"{t.name} runs" for t in self.reactions.live() if t not in resting]
        words += [f"{t.name} waits for an answer it acts on" for t in self.reactions.owed() if t not in resting]
        words += ["a poller reads" for thread, wake in pollers.items() if not wake.at_rest() and thread not in resting]
        if self.clock.running:
            words.append("what was set for later runs")
        words += self._parts_busy()
        # Both at once: no pass made, nobody woken, while the others were
        # looked at (a pass may start a thread and end before its poller is
        # looked at)
        if not words and (any(wake.passes != n for wake, n in passes) or self._resting() != resting
                          or [t for t in self.reactions.live() if t not in resting]):
            words.append("the node moved while it was looked at")
        return words

    def _rest_names(self) -> list:
        """Who rests on what, in words (the trace's)."""
        with self._rests_lock:
            rests = list(self._rests)
        out = []
        for r in rests:
            f = sys._current_frames().get(r.thread.ident)
            where = []
            while f is not None and len(where) < 3:
                if "playback_clocks" not in f.f_code.co_filename and "threading" not in f.f_code.co_filename:
                    where.append(f"{f.f_code.co_filename.rsplit('/', 1)[-1]}:{f.f_lineno}:{f.f_code.co_name}")
                f = f.f_back
            out.append((r.thread.name, "sock" if r.sock is not None else "cond",
                        None if r.deadline is None else round(r.deadline % 1000, 3), where))
        return out

    def _pollers_by_thread(self) -> dict:
        """One told to stop is a poller until its thread has ended: the clock
        stepped over its last pass, a join of it ran out, and it read on
        beside the poller the test started next."""
        return {backend._thread: wake for backend, wake in self._wakes
                if backend._thread is not None and backend._thread.is_alive()}

    def _next(self):
        """(when, what to do then) of the earliest thing due, or (None, None)."""
        due = [(at, wake.set) for wake in self.pollers() if (at := wake.due()) is not None]
        if (at := self.clock.due()) is not None:
            due.append((at, None))          # the jump runs it
        with self._rests_lock:
            rests = list(self._rests)
        due += [(r.deadline, r.ran_out) for r in rests if r.deadline is not None and not r.struck]
        for part in self._all_parts():
            if (at := getattr(part, "due", lambda: None)()) is not None:
                due.append((at, getattr(part, "fire", None)))
        return min(due, key=lambda d: d[0], default=(None, None))

    def until(self, pred, timeout: float) -> bool:
        """`pred` holds — read at each beat; whenever it does not and the world
        is at rest, the clock is moved to the next thing due and that thing
        happens (a poller's read, a frame of the meter, what was set for
        later). False once `timeout` of the clock has passed. While the world
        is not at rest the clock moves with the wall, as before: a party the
        ledger does not know yet costs the real time it costs, it is never
        stepped over. So `timeout` is only the bound of the wait."""
        if not self.driven:
            return pulse.wait(pred, timeout)
        clock = self.clock
        end = clock.monotonic() + timeout
        self._to_the_bound = False
        while True:
            with pulse._cv:
                seen = pulse._beats
            if pred():
                return True
            now = clock.monotonic()
            if now >= end:
                # What a jump to the bound itself set off (a silence ending
                # there) is made of before the answer — waited for no longer
                # than the wait itself would have lasted on the wall. A bound
                # the wall reached while the world worked is the bound.
                if self._to_the_bound:
                    pulse.wait(lambda: pred() or not self.busy(), min(self.REST_S, timeout))
                return bool(pred())
            if not self.busy():
                self._step_to(end, seen)
                continue
            self._wake_overdue()
            with pulse._cv:
                if pulse._beats == seen:
                    pulse._cv.wait(min(Pulse.UNTOLD_S, max(end - clock.monotonic(), 0.001)))

    def _step_to(self, end: float, seen: int) -> None:
        """At rest: the clock to the next thing due (no further than `end`, no
        longer than a part's step), that thing done, and every wait whose
        time came woken — unless anything of the ledger moved since `seen`
        (the pulse's count before it was read): the ledger is read party by
        party, and a party that left one wait for another between two looks
        is no rest; the caller reads it again."""
        clock = self.clock
        now = clock.monotonic()
        when, fire = self._next()
        with pulse._cv:
            if pulse._beats != seen:
                return
        if when is None or when > end:
            when, fire = end, None
        step = self._step()
        if step is not None and when - now > step:
            when, fire = now + step, None
        self.trace.append((round(now % 1000, 3), round(when - now, 3), getattr(fire, "__qualname__", None))
                          + ((self._rest_names(),) if fire is None else ()))
        self._to_the_bound = when >= end
        clock.jump(max(0.0, when - now))     # a zero jump runs what is due by now
        with pulse._cv:
            jumped = pulse._beats
        if fire is not None:
            fire()
        self._wake_overdue()
        with pulse._cv:
            if pulse._beats == jumped and when <= now:   # a step that set nothing off: a beat or the floor
                pulse._cv.wait(Pulse.UNTOLD_S)

    def drives(self) -> bool:
        """Is the calling thread the one that moves the clock — the test's own?"""
        return threading.current_thread() is threading.main_thread()

    def _wake_overdue(self) -> None:
        """Every wait whose time the clock has reached is woken now — one due
        at the same instant as the step's own included — never left to wake
        by the wall."""
        now = self.clock.monotonic()
        with self._rests_lock:
            rests = list(self._rests)
        for r in rests:
            if r.deadline is not None and r.deadline <= now and not r.struck:
                r.ran_out()
        for wake in self.pollers():
            wake.wake_if_due(now)

    def passes(self, seconds: float) -> None:
        """`seconds` of the clock go by, the world doing what it does in them
        — an absence shown by waiting, at rest, over the same seconds."""
        self.until(lambda: False, seconds)


def wire(monkeypatch) -> World:
    """Called by the fixture that makes a test's fake HQPlayer: every
    HqpBackend made in the test wakes its poller through a StepEvent, the
    manager's status pushes and the threads' ends beat the pulse, and the
    playback modules read the test's clock (the real one until it jumps)."""
    import importlib
    from playback import hqp_backend, manager

    world = World(JumpClock(), Reactions())
    world.clock.install(monkeypatch, *(importlib.import_module(name) for name in JUMPED))
    world.reactions.install(monkeypatch)

    made = hqp_backend.HqpBackend.__init__

    def init(self, *args, **kwargs):
        made(self, *args, **kwargs)
        self._wake = StepEvent(world.clock)
        world._wakes.append((self, self._wake))
    monkeypatch.setattr(hqp_backend.HqpBackend, "__init__", init)

    push = manager.PlaybackManager._push_status

    def pushed(self, *args, **kwargs):
        try:
            return push(self, *args, **kwargs)
        finally:
            pulse.beat()
    monkeypatch.setattr(manager.PlaybackManager, "_push_status", pushed)

    from playback import hqp_meter
    wait_on, came = hqp_meter.wait_on, hqp_meter.HqpMeter._came

    clocked_wait_on = clock_wait_on(wait_on)

    def waited(sock, event, timeout, waker):
        if event != selectors.EVENT_READ or timeout is not None:
            return clocked_wait_on(sock, event, timeout, waker)
        world.meter.waits(sock)     # the session's read of frames: no limit, ended by bytes or a stop
        try:
            return clocked_wait_on(sock, event, timeout, waker)
        finally:
            world.meter.woke()

    def counted(meter, sock, at, sounds, hop):
        try:
            return came(meter, sock, at, sounds, hop)
        finally:
            world.meter.took(sock, len(sounds))
    monkeypatch.setattr(hqp_meter, "wait_on", waited)
    monkeypatch.setattr(hqp_meter.HqpMeter, "_came", counted)
    join = threading.Thread.join

    def joined(thread, timeout=None):
        """A join on the test's thread is a wait of the clock's: what the
        thread waits for comes as the clock is moved."""
        if (current is world and world.driven and world.drives() and thread is not threading.current_thread()
                and thread.is_alive()):
            world.until(lambda: not thread.is_alive(), 3600.0 if timeout is None else timeout)
            if thread.is_alive() and timeout is not None:
                return None
        return join(thread, timeout)
    monkeypatch.setattr(threading.Thread, "join", joined)

    import hqplayer_client
    from playback import hqp_link
    monkeypatch.setattr(hqplayer_client, "wait_on", clock_wait_on(hqplayer_client.wait_on))
    # imported by name there: the owed add's own reads
    monkeypatch.setattr(hqp_link, "wait_on", clock_wait_on(hqp_link.wait_on))
    clocked_threading = _ClockThreading()
    from playback import hqp_diagnostics
    from streaming import proxy as streaming_proxy
    for module in (hqp_link, hqp_backend, hqp_diagnostics, manager, streaming_proxy):
        assert getattr(module, "threading") is threading, f"{module.__name__} has no `threading` to stand in for"
        monkeypatch.setattr(module, "threading", clocked_threading)
    monkeypatch.setattr(sys.modules[__name__], "current", world)
    return world


# The world of the test that runs, while it runs (wire); None between tests
current = None

# The fake HQPlayers alive: each says whether it holds a command (busy)
FAKES: "weakref.WeakSet" = weakref.WeakSet()


def passes(seconds: float) -> None:
    """`seconds` of the test's clock go by (World.passes), or of the wall
    where the test has no world."""
    if current is not None:
        current.passes(seconds)
    else:
        _time.sleep(seconds)


def wait(pred, timeout: float) -> bool:
    """`pred` holds: by the test's world where it has one (World.until), else
    read at each beat on the wall (Pulse.wait). A wait that ends unmet says
    the driver's last steps and what is not at rest (the test's red names
    them)."""
    if current is None:
        return pulse.wait(pred, timeout)
    if current.until(pred, timeout):
        return True
    print("the wait ended unmet; the clock's last steps (at, by, what):", list(current.trace),
          "; not at rest:", current.busy(), file=sys.stderr)
    return False


class MeterLedger:
    """The meter's reader and the fakes' meter ports, counted for the
    driver: the frames each port sent on each connection (by the reader's
    port) against those the reader parsed, and whether the reader is back
    in its wait. At rest only with every frame sent taken and the reader
    waiting — what it tells of a read (_came) is told before it waits."""

    def __init__(self):
        self._lock = threading.Lock()
        self._sent: dict = {}
        self._taken: dict = {}
        self._socks: dict = {}      # the reader's port → its socket, while it reads
        self._reading = False

    def accepted(self, port: int) -> None:
        with self._lock:
            self._sent.setdefault(port, 0)

    def sending(self, port: int, frames: int) -> None:
        """Before the bytes go out."""
        with self._lock:
            self._sent[port] = self._sent.get(port, 0) + frames
        pulse.beat()

    def gone(self, port: int) -> None:
        with self._lock:
            self._sent.pop(port, None)
            self._taken.pop(port, None)
        pulse.beat()

    def waits(self, sock) -> None:
        with self._lock:
            self._reading = False
            try:
                self._socks[sock.getsockname()[1]] = sock
            except OSError:
                pass        # closed already: nothing of it is waited for
        pulse.beat()

    def woke(self) -> None:
        with self._lock:
            self._reading = True
        pulse.beat()

    def took(self, sock, frames: int) -> None:
        try:
            port = sock.getsockname()[1]
        except OSError:
            return          # closed as it read: its port is forgotten at the next look (busy)
        with self._lock:
            self._taken[port] = self._taken.get(port, 0) + frames
            self._socks[port] = sock
        pulse.beat()

    def busy(self):
        with self._lock:
            # A reader's socket closed with frames unread reads none of them
            for p, sock in list(self._socks.items()):
                if sock.fileno() == -1:
                    self._sent.pop(p, None)
                    self._taken.pop(p, None)
                    del self._socks[p]
            unread = sum(n - self._taken.get(p, 0) for p, n in self._sent.items() if n > self._taken.get(p, 0))
            if unread:
                return f"the meter's reader has {unread} frames to read"
            if self._reading and any(self._sent.values()):
                return "the meter's reader is at a read"
        return None


class Rest:
    """One wait of a node's thread the test's clock knows: until `deadline`
    by that clock (None: until notified), on a socket (`sock`, for `event`,
    beside a `waker`) or on a Condition. At rest while nobody has woken it —
    a notifier strikes it before the thread runs, the driver when its time
    comes — and, for a socket, while the socket is not ready and the waker
    not woken: an answer in the kernel is work, whoever has yet to read it."""

    def __init__(self, world, deadline, sock=None, event=None, waker=None):
        self.thread = threading.current_thread()
        self.world, self.deadline = world, deadline
        self.sock, self.event, self.waker = sock, event, waker
        self.struck = False
        self.timed_out = False
        self.woke = threading.Event()
        self._wake_socket = None
        self._lock = threading.Lock()

    def rests(self) -> bool:
        if self.struck:
            return False
        if self.deadline is not None and self.world.clock.monotonic() >= self.deadline:
            return False            # its time has come: it wakes, by the wall if not by the driver
        if self.sock is not None and _unacked(self.sock):
            return False            # what it sent is on its way: the peer has yet to see it
        if self.waker is not None and getattr(self.waker, "_woken", False):
            return False
        if self.sock is not None:
            try:
                with selectors.DefaultSelector() as sel:
                    sel.register(self.sock, self.event)
                    if sel.select(0):
                        return False
            except (OSError, ValueError):
                return False        # closed under it: it wakes
        return True

    def strike(self) -> bool:
        """Woken: working from here, before it runs. False when it was woken
        already."""
        with self._lock:
            if self.struck:
                return False
            self.struck = True
        self.woke.set()
        pulse.beat()
        return True

    def ran_out(self) -> None:
        """Its time came by the clock (World.until) — unless a notifier woke
        it first: then it was notified, not timed out."""
        with self._lock:
            if self.struck:
                return
            self.struck = self.timed_out = True
        self.woke.set()
        pulse.beat()
        if self._wake_socket is not None:
            try:
                self._wake_socket.send(b"!")
            except OSError:
                pass        # the wait ended and closed it meanwhile: nothing to wake


def _unacked(sock) -> bool:
    """Bytes this socket sent that its peer has not acknowledged yet (Linux's
    SIOCOUTQ). It covers the stretch where they are in neither end's buffer,
    and runs on past their arrival by at most one delayed acknowledgement
    (40-60 ms on loopback while the peer has not read them): work a little
    longer, never rest too soon. Where the call does not exist (Windows), no
    such stretch is seen."""
    if fcntl is None:
        return False
    try:
        return struct.unpack("i", fcntl.ioctl(sock.fileno(), termios.TIOCOUTQ, b"\0\0\0\0"))[0] > 0
    except (OSError, ValueError):
        return False        # closed under it: nothing is on its way


def _clock_rest(world, timeout):
    return None if timeout is None else world.clock.monotonic() + timeout


class ClockCondition(threading.Condition):
    """threading.Condition to the playback modules (wire): a wait is a Rest
    the test's clock knows — its limit by that clock — and `notify` strikes
    each waiter it wakes before that waiter runs, so the world is never read
    at rest between the two. Outside a test's world it is the Condition."""

    def __init__(self, lock=None):
        super().__init__(lock)
        self._clock_waiters: list = []

    def wait(self, timeout=None):
        world = current
        if world is None:
            return super().wait(timeout)
        if not self._is_owned():
            raise RuntimeError("cannot wait on un-acquired lock")
        rest = Rest(world, _clock_rest(world, timeout))
        self._clock_waiters.append(rest)
        world.rest_begins(rest)
        saved = self._release_save()
        try:
            while not rest.woke.is_set():
                left = None if rest.deadline is None else rest.deadline - world.clock.monotonic()
                if left is not None and left <= 0:
                    with rest._lock:
                        if not rest.struck:
                            rest.struck = rest.timed_out = True
                    break
                rest.woke.wait(left)
            return not rest.timed_out
        finally:
            rest.struck = True
            self._acquire_restore(saved)
            if rest in self._clock_waiters:
                self._clock_waiters.remove(rest)
            world.rest_ends(rest)

    def wait_for(self, predicate, timeout=None):
        world = current
        if world is None:
            return super().wait_for(predicate, timeout)
        end = None if timeout is None else world.clock.monotonic() + timeout
        result = predicate()
        while not result:
            if end is not None:
                left = end - world.clock.monotonic()
                if left <= 0:
                    break
                self.wait(left)
            else:
                self.wait()
            result = predicate()
        return result

    def notify(self, n=1):
        if not self._is_owned():
            raise RuntimeError("cannot notify on un-acquired lock")
        for rest in self._clock_waiters[:n]:
            self._clock_waiters.remove(rest)
            rest.strike()
        super().notify(n)

    def notify_all(self):
        self.notify(len(self._clock_waiters) + len(self._waiters))


class ClockEvent(threading.Event):
    """threading.Event over a ClockCondition."""

    def __init__(self):
        super().__init__()
        self._cond = ClockCondition(threading.Lock())


class _ClockThreading(types.ModuleType):
    """`threading` to a playback module under a test's world: its Condition
    and Event on the test's clock, the rest the real module's."""

    def __init__(self):
        super().__init__("threading")
        self.Condition, self.Event = ClockCondition, ClockEvent

    def __getattr__(self, name):
        return getattr(threading, name)


def clock_wait_on(real):
    """hqplayer_client.wait_on under a test's world: the wait is a Rest with
    its limit by the test's clock, woken early by the driver when that time
    comes ("timeout") — never by the wall alone while the clock is moved."""
    def wait_on(sock, event, timeout, waker):
        world = current
        if world is None:
            return real(sock, event, timeout, waker)
        rest = Rest(world, _clock_rest(world, timeout), sock, event, waker)
        r, w = socket.socketpair()
        rest._wake_socket = w
        world.rest_begins(rest)
        try:
            with selectors.DefaultSelector() as sel:
                sel.register(sock, event)
                sel.register(waker, selectors.EVENT_READ)
                sel.register(r, selectors.EVENT_READ)
                while True:
                    left = None if rest.deadline is None else rest.deadline - world.clock.monotonic()
                    events = sel.select(None if left is None else max(left, 0.0))
                    if not events and left is not None and left <= 0:
                        return "timeout"
                    if any(key.fileobj is waker for key, _ in events):
                        return "woken"
                    if any(key.fileobj is sock for key, _ in events):
                        return "ready"
                    if any(key.fileobj is r for key, _ in events):
                        r.recv(16)
        finally:
            rest.struck = True
            world.rest_ends(rest)
            r.close()
            w.close()
    return wait_on


class MeterReader:
    """The HQPlayer meter's one reader (the module singleton, made before any
    test: its idle wait is no rest the clock knows) as the driver sees it:
    at work from a wish that wakes it — due, a target, someone wanting
    frames — through its connect, to its first wait for frames (MeterLedger
    counts from there)."""

    def busy(self):
        from playback import hqp_meter
        meter = hqp_meter.meter
        with meter._cond:
            if getattr(meter, "_connecting", False):
                return "the meter's reader connects"
            if meter._due and meter._target is not None and meter._wanted_locked():
                return "the meter's reader is asked to connect"
        return None


def _active_stage():
    """The DLNA side's Stage, where the test made one (stage)."""
    dlna = sys.modules.get("playback.dlna_backend")
    st = getattr(dlna, "asyncio", None) if dlna is not None else None
    return st if isinstance(st, Stage) else None


# -- the DLNA node and its renderers on the test's clock ---------------------------------------

import asyncio as _asyncio  # noqa: E402
from urllib.parse import urlparse as _urlparse  # noqa: E402


class _Job:
    """Something under way on a stage: a task the node started, a request a
    fake renderer is answering, an event it sends."""

    def __init__(self, what: str, key=None):
        self.what, self.key = what, key     # key: (port, action) of the request a renderer answers
        self.nap = None                     # the sleep on the clock it is in
        self.gate = None                    # the gate the test holds it at (Stage.held)
        self.asking = None                  # (port, action) of the request it waits on the answer to

    def rests(self) -> bool:
        gate, nap = self.gate, self.nap     # each read once: the task's thread clears them
        return (gate is not None and not gate.is_set()) or (nap is not None and not nap.struck)


class _Nap:
    """One sleep on the clock: until `until`, on `loop`."""

    def __init__(self, until: float, loop):
        self.until, self.loop = until, loop
        self.woke = _asyncio.Event()
        self.struck = False     # its time came: the sleeper counts as working from here


class Stage:
    """`asyncio` to playback.dlna_backend, and the ledger of what one test's
    DLNA node and its fake renderers have under way.

    The node reads a renderer's position every POLL_S and the renderer plays
    by the clock, so "three seconds into the track" cost three seconds and
    "nothing was sent" a sleep long enough for the polls that would have
    sent it. Here both are on the test's clock (the JumpClock the node's
    `time` is): the node's `asyncio.sleep` ends when that clock has moved
    its length on — by the real time passing, as before, or by a jump — and
    a renderer's position, a Seek's delay and a slow answer read the same
    clock. `reads(n)` is n seconds of playing as the node meets them: the
    clock a second on, and everything that set off run to its end.

    **At rest** is said of the ledger, never guessed from a silence: every
    task the node started (each goes through this `ensure_future` or
    `run_coroutine_threadsafe`) and every request or event of a renderer has
    ended, or sleeps on the clock for a time that has not come, or waits at
    a gate the test holds (FakeRenderer.hold) — the node's task that waits
    on that request's answer with it. A sleeper whose time a jump brought
    counts as working from the jump itself, on the jumping thread, before
    it has run one instruction: a poll asleep when the clock moves its
    interval on makes one whole pass before the stage is at rest again."""

    REST_S = 20.0       # of the real clock: what turns a hang into a red, naming who was not at rest

    def __init__(self):
        self._lock = threading.Lock()
        self._jobs: set = set()
        self._at: dict = {}         # asyncio task → the job it runs
        self._naps: set = set()
        self._clock = None
        self.moved: list = []       # callables a jump calls after the sleepers: a renderer's look at its track's end
        # Parts of the names of jobs the test keeps under way by design
        self.parked: set = set()

    def __getattr__(self, name):
        return getattr(_asyncio, name)

    @property
    def clock(self) -> JumpClock:
        """The node's `time`, read at each use: the fixture of a fake
        HQPlayer (`wire`) puts its own clock there whenever it is made, and
        a test has one clock."""
        from playback import dlna_backend
        clock = dlna_backend.time
        if not isinstance(clock, JumpClock):
            return self._clock      # past the test's end: what still sleeps reads the clock it had
        if clock is not self._clock:
            self._clock = clock
            clock.woken.append(self._moved)
        return clock

    # the ledger
    def _begins(self, what: str, key=None) -> _Job:
        job = _Job(what, key)
        with self._lock:
            self._jobs.add(job)
        pulse.beat()
        return job

    def _ends(self, job: _Job) -> None:
        with self._lock:
            self._jobs.discard(job)
        pulse.beat()

    async def _runs(self, job: _Job, coro):
        task = _asyncio.current_task()
        with self._lock:
            self._at[task] = job
        try:
            return await coro
        finally:
            with self._lock:
                del self._at[task]

    @staticmethod
    def _named(coro) -> str:
        return getattr(coro, "__qualname__", None) or repr(coro)

    # `asyncio` as the node calls it
    def ensure_future(self, coro_or_future, *, loop=None):
        if not _asyncio.iscoroutine(coro_or_future):
            return _asyncio.ensure_future(coro_or_future, loop=loop)
        job = self._begins(self._named(coro_or_future))
        task = _asyncio.ensure_future(self._runs(job, coro_or_future), loop=loop)
        # Over a turn of the loop after the task: what the node hung on its
        # end (a failure said, an error cleared) has run by then
        task.add_done_callback(lambda t: t.get_loop().call_soon(self._ends, job))
        return task

    def run_coroutine_threadsafe(self, coro, loop):
        job = self._begins(self._named(coro))
        future = _asyncio.run_coroutine_threadsafe(self._runs(job, coro), loop)
        future.add_done_callback(lambda f: loop.call_soon_threadsafe(self._ends, job))
        return future

    async def sleep(self, seconds: float, result=None):
        if seconds <= 0:
            return await _asyncio.sleep(0, result)
        loop = _asyncio.get_running_loop()
        nap = _Nap(self.clock.monotonic() + seconds, loop)
        with self._lock:
            job = self._at.get(_asyncio.current_task())
            self._naps.add(nap)
            if job is not None:
                job.nap = nap
        pulse.beat()        # a pass ended: its poll is back at its wait
        try:
            while (left := nap.until - self.clock.monotonic()) > 0:
                timer = loop.call_later(left, self._strike, nap)
                try:
                    await nap.woke.wait()
                finally:
                    timer.cancel()
                nap.woke.clear()
        finally:
            with self._lock:
                self._naps.discard(nap)
                if job is not None:
                    job.nap = None
        return result

    def _strike(self, nap: _Nap) -> None:
        """On the sleeper's loop, its time come by the real clock."""
        if nap.until <= self.clock.monotonic():
            nap.struck = True
        nap.woke.set()

    def _moved(self) -> None:
        """The clock jumped (on the jumping thread): the sleepers whose time
        it brought are working from here, and each renderer looks at its
        track's end before the jump returns."""
        now = self.clock.monotonic()
        with self._lock:
            due = [nap for nap in self._naps if nap.until <= now and not nap.struck]
            for nap in due:
                nap.struck = True
        for nap in due:
            nap.loop.call_soon_threadsafe(nap.woke.set)
        for look in list(self.moved):
            look()

    # a fake renderer's side
    @contextlib.contextmanager
    def doing(self, what: str, key=None):
        """The calling task is at `what` for the block — a request it
        answers (`key`: its port and action), an event it sends."""
        job, task = self._begins(what, key), _asyncio.current_task()
        with self._lock:
            before, self._at[task] = self._at.get(task), job
        try:
            yield
        finally:
            with self._lock:
                if before is None:
                    del self._at[task]
                else:
                    self._at[task] = before
            self._ends(job)

    @contextlib.contextmanager
    def held(self, gate):
        """The calling task waits at `gate` (a threading.Event the test
        sets), for the block: at rest until the test lets it go, and at
        work from that moment — read off the gate on the test's own thread,
        never off the task, which runs on only once its loop and the thread
        that woke it are scheduled. A rest judged in between stepped the
        clock past a load the test had just let go (B-337)."""
        with self._lock:
            job = self._at[_asyncio.current_task()]
            job.gate = gate
        pulse.beat()
        try:
            yield
        finally:
            job.gate = None

    # the test's side
    def busy(self) -> list:
        """What is not at rest, in words; empty at rest."""
        with self._lock:
            answers_wait = {job.key for job in self._jobs if job.key is not None and job.rests()}
            return sorted(job.what for job in self._jobs
                          if not job.rests() and job.asking not in answers_wait
                          and not any(part in job.what for part in self.parked))

    def due(self):
        """When the earliest sleeper's time comes, by the clock; or None."""
        with self._lock:
            return min((nap.until for nap in self._naps if not nap.struck), default=None)

    def rest(self, timeout: float = REST_S) -> None:
        """Everything under way has ended, or waits for the clock or the
        test — or the test fails naming what did not."""
        if not pulse.wait(lambda: not self.busy(), timeout):
            raise AssertionError("not at rest: " + "; ".join(self.busy()))

    def reads(self, n: int = 1, *, seconds: float = 1.0) -> None:
        """`n` times: the clock `seconds` on, and all of it made of — the
        renderer's own move at its track's end and the event of it, the
        pass of each poll the jump woke, whatever those set off."""
        for _ in range(n):
            # What is under way ends first: the clock moved under a load
            # would count seconds of its milliseconds
            self.rest()
            self.clock.jump(seconds)
            self.rest()


def stage(monkeypatch) -> Stage:
    """The test's Stage, made at the first call (by the fixture that makes a
    test's fake renderers, and by whoever else asks): the DLNA backend's
    `asyncio` from here to the test's end, its clock the JumpClock `wire`
    installed or one of its own where no fake HQPlayer is in the test."""
    from playback import dlna_backend

    if isinstance(dlna_backend.asyncio, Stage):
        return dlna_backend.asyncio
    made = Stage()
    if not isinstance(dlna_backend.time, JumpClock):
        JumpClock().install(monkeypatch, dlna_backend)
    monkeypatch.setattr(dlna_backend, "asyncio", made)

    asked = dlna_backend._Requester.async_http_request

    async def asking(requester, http_request):
        job = made._at.get(_asyncio.current_task())
        if job is None:
            return await asked(requester, http_request)
        action = (http_request.headers or {}).get("SOAPAction", "").strip('"').rpartition("#")[2]
        job.asking = (_urlparse(http_request.url).port, action)
        try:
            return await asked(requester, http_request)
        finally:
            job.asking = None
    monkeypatch.setattr(dlna_backend._Requester, "async_http_request", asking)
    return made


# -- a clock that moves only while everyone waits ----------------------------------------------

class _Rest:
    """One wait on the virtual clock: until `deadline` (None: until notified)."""

    def __init__(self, thread, deadline, wake, answer, order):
        self.thread, self.deadline, self.wake, self.answer, self.order = thread, deadline, wake, answer, order
        self.over = False
        self.ran_out = False


class _Work:
    """A thread's work as the clock counts it (VClock.work): at work from
    the moment it is announced — before its thread exists — until `ended`."""

    def __init__(self, clock, name):
        self._clock, self.name = clock, name
        self.thread = None
        self.over = False

    def runs(self) -> None:
        """Called on the thread that does the work, as it begins."""
        with self._clock._cv:
            self.thread = threading.current_thread()

    def ended(self) -> None:
        with self._clock._cv:
            self.over = True
            self._clock._cv.notify_all()

    def busy(self):
        """Under the clock's lock: None at rest, else what it is doing."""
        clock = self._clock
        if self.over or self.thread in clock._resting:
            return None
        asked = clock._asking.get(self.thread)
        if asked is not None and clock._answers_held:
            return None
        if self.thread is None:
            return f"{self.name} has not begun"
        return f"{self.name} is at work" + (f" (asking {asked})" if asked is not None else "")


class VClock:
    """`time` to the modules it is put into and the clock of the fakes they
    talk to: a time that stands still while anyone works and moves, when
    everyone waits, straight to the next thing due. The real time a thread
    takes — a database commit, a collection, a container starved for a
    second and a half — is then no time at all to what is being timed: a
    silence, a margin, a hold keep the product's own length, measured on a
    clock no load reaches.

    **Who moves it.** Only `until`, on the thread that made the clock — the
    test's own, the driver: the test is never doing something while time
    passes, and everything it does lands on a world at rest.

    **The rule of rest.** The driver moves the clock only when every
    participant is at rest, and these are the only rests there are:

    - A thread in a wait on the clock (`sleep`, a `VCondition`'s `wait`),
      from the moment the wait is entered in the clock's ledger until it is
      struck out — by the notifier or by the driver, on its own thread and
      under the clock's lock. A woken thread therefore counts as working
      before it has run one instruction, however long the machine keeps it
      from running; nothing is read off whether a thread "seems" blocked.
      A thread that is nobody's work is counted only so: what it does once
      woken must be someone's rest to wait for (a fake's handler holding an
      answer: its asker's).
    - A piece of work announced with `work` (a sitting's thread) is at work
      from the announcement — before its thread exists — until it says it
      ended; in between it rests only in such a wait, or inside a call it
      is `asking` while a fake holds that call's answer (`sleep(...,
      answer=True)` on the fake's side: the asker waits on a socket for
      what the clock alone will release).
    - A reader of a socket (MeterReads) is at rest only in its wait for
      the socket's next bytes with every frame sent to it already taken.
      A frame is "sent" when the fake counts it, before the bytes go out,
      and "taken" when the reader's parser counts it; the reader is back
      in its wait only after everyone it tells of the read has been told.

    At rest, the driver takes the earliest thing due — a source's (a
    fake's burst of frames) before a wait that ends at the same instant,
    waits in the order they were entered — sets the time to it, lets it
    happen, and waits for rest again: between two rests one thing happened,
    at one instant, and all it set off ran to its own next wait.

    **A hang is a red.** A participant that does not come to rest within
    REST_S of the real clock fails the test, naming who was not at rest.
    That bound is the one real time left, and it only ever turns a green
    into a red.

    `lag`, when given, is called wherever a thread of this world comes
    back from a wait and between the driver's steps: a place the machine
    may keep a thread from running. A test of the clock stalls there to
    show that nothing moves by it."""

    REST_S = 120.0

    def __init__(self, lag=None):
        self._cv = threading.Condition()
        self._driver = threading.current_thread()
        self._now = _time.time()
        self._resting: dict = {}        # thread → its _Rest
        self._entered = 0
        self._asking: dict = {}         # thread → the call it waits on a fake's answer to
        self._answers_held = 0
        self._parts: list = []          # what must be at rest: each has busy() → None | words
        self._sources: list = []        # what comes due by itself: each has due() and fire(now)
        self._lag = lag

    def __getattr__(self, name):
        return getattr(_time, name)

    # the module `time` as the product reads it
    def time(self) -> float:
        return self._now

    def monotonic(self) -> float:
        return self._now

    def sleep(self, seconds: float, *, answer: bool = False) -> None:
        """`seconds` of the clock, on a thread that is not the driver.
        `answer`: the sleeper is a fake holding back an answer — whoever is
        `asking` rests with it."""
        assert threading.current_thread() is not self._driver, "the driver waits with `until`"
        woken = threading.Event()
        self._rests(seconds, woken.set, answer)
        woken.wait()
        self.lagged()

    def lagged(self) -> None:
        if self._lag is not None:
            self._lag()

    # the ledger of rests
    def _rests(self, timeout, wake, answer=False) -> _Rest:
        with self._cv:
            self._entered += 1
            rest = _Rest(threading.current_thread(), None if timeout is None else self._now + timeout,
                         wake, answer, self._entered)
            self._resting[rest.thread] = rest
            self._answers_held += answer
            self._cv.notify_all()
        return rest

    def _strike(self, rest: _Rest, ran_out: bool = False) -> bool:
        """The rest is over, said by whoever ends it; False when it was
        over already."""
        with self._cv:
            if rest.over:
                return False
            rest.over, rest.ran_out = True, ran_out
            del self._resting[rest.thread]
            self._answers_held -= rest.answer
            return True

    # who must be at rest
    def work(self, name: str) -> _Work:
        work = _Work(self, name)
        with self._cv:
            self._parts.append(work)
        return work

    def watch(self, part) -> None:
        with self._cv:
            self._parts.append(part)

    def source(self, source) -> None:
        self._sources.append(source)

    @contextlib.contextmanager
    def asking(self, what: str):
        """The calling thread waits on a fake's answer to `what` for the
        block."""
        me = threading.current_thread()
        with self._cv:
            self._asking[me] = what
        try:
            yield
        finally:
            with self._cv:
                del self._asking[me]

    # the driver
    def until(self, cond, timeout=60.0) -> bool:
        """`cond` holds — read each time the world is at rest, the clock
        moved to the next thing due while it does not; False once `timeout`
        of the clock has passed (None: no such bound). Returns with the
        world at rest. What only the real clock brings (a thread that is no
        participant) is waited for while nothing is due, REST_S at most."""
        assert threading.current_thread() is self._driver, "the clock is moved by the thread that made it"
        end = None if timeout is None else self._now + timeout
        idle = None
        while True:
            self._settle()
            if cond():
                return True
            due = self._next()
            if due is None:
                idle = idle or _real_monotonic() + self.REST_S
                if _real_monotonic() > idle:
                    return False
                with self._cv:
                    self._cv.wait(Pulse.UNTOLD_S)
                continue
            if end is not None and due[0] > end:
                self._now = end
                return False
            idle = None
            self._happens(*due)
            self.lagged()

    def _settle(self) -> None:
        limit = _real_monotonic() + self.REST_S
        with self._cv:
            while True:
                self._parts = [p for p in self._parts if not getattr(p, "over", False)]
                busy = [words for p in self._parts if (words := p.busy()) is not None]
                if not busy:
                    return
                left = limit - _real_monotonic()
                if left <= 0:
                    raise AssertionError(f"not at rest after {self.REST_S:.0f} s of the real clock: "
                                         + "; ".join(busy))
                # A participant's rest read off the product's own state (a
                # socket it now holds, a tap let go) is told by no beat
                self._cv.wait(min(left, Pulse.UNTOLD_S))

    def _next(self):
        """(when, what) of the earliest thing due, or None."""
        due = [(at, 0, n, s) for n, s in enumerate(self._sources) if (at := s.due()) is not None]
        with self._cv:
            due += [(r.deadline, 1, r.order, r) for r in self._resting.values() if r.deadline is not None]
        if not due:
            return None
        at, _, _, what = min(due, key=lambda d: d[:3])
        return at, what

    def _happens(self, at: float, what) -> None:
        self._now = max(self._now, at)
        if isinstance(what, _Rest):
            if self._strike(what, ran_out=True):
                what.wake()
        else:
            what.fire(self._now)


class VCondition:
    """`threading.Condition` to a thread whose waits are the product's own
    timed waits: `wait(timeout)` is a rest on the clock, its timeout the
    clock's. A notify strikes the rests out before it returns, so the
    waiters count as working from the notifier's own instant."""

    def __init__(self, clock: VClock):
        self._clock = clock
        self._real = threading.Condition()
        self._rests: list = []

    def __enter__(self):
        return self._real.__enter__()

    def __exit__(self, *exc):
        return self._real.__exit__(*exc)

    def _wake(self) -> None:
        with self._real:
            self._real.notify_all()

    def wait(self, timeout=None) -> bool:
        rest = self._clock._rests(timeout, self._wake)
        self._rests.append(rest)
        # `over` is set before the waker takes this condition's lock, which
        # this thread holds from the read below into the wait: never missed
        while not rest.over:
            self._real.wait()
        if rest in self._rests:
            self._rests.remove(rest)
        self._clock.lagged()
        return not rest.ran_out

    def notify_all(self) -> None:
        rests, self._rests = self._rests, []
        for rest in rests:
            self._clock._strike(rest)
        self._real.notify_all()


class MeterReads:
    """The HQPlayer meter's reader (hqp_meter's one thread) as a participant
    of the clock: the frames a fake's meter port sent on each connection,
    by the reader's port, against the frames the reader parsed from its
    socket. While a tap is told of its reads the clock waits for the
    reader to be in its wait for more — on the socket the meter holds, the
    fake's end of it accepted, every frame sent already parsed (the taps
    are told before it waits again). With no tap nobody reads its reads:
    it is not asked.

    One burst is one read: the fake sends a burst in one `sendall`, far
    under the loopback's segment, and the clock sends the next only once
    this one is taken (2 142 reads of test_hqp_ab.py, none in parts)."""

    def __init__(self, clock: VClock, meter):
        self._clock, self._meter = clock, meter
        self._sent: dict = {}       # the reader's port → frames the fake sent it
        self._taken: dict = {}      # the reader's port → frames it parsed
        self._at = None             # (the socket, its port) the reader waits on
        self._thread = None

    # the fake's side
    def accepted(self, port: int) -> None:
        with self._clock._cv:
            self._sent.setdefault(port, 0)
            self._clock._cv.notify_all()

    def sending(self, port: int, frames: int) -> None:
        """Before the bytes go out: the reader is not at rest from here."""
        with self._clock._cv:
            self._sent[port] += frames

    # the reader's side
    def waits(self, sock) -> None:
        with self._clock._cv:
            self._at, self._thread = (sock, sock.getsockname()[1]), threading.current_thread()
            self._clock._cv.notify_all()

    def woke(self) -> None:
        with self._clock._cv:
            self._at = None

    def took(self, sock, frames: int) -> None:
        port = sock.getsockname()[1]
        with self._clock._cv:
            self._taken[port] = self._taken.get(port, 0) + frames

    def busy(self):
        # The meter's lock inside the clock's, never the other way round:
        # the reader's own hooks (waits, took) run outside the meter's lock
        with self._meter._cond:
            tapped, sock = bool(self._meter._taps), self._meter._sock
        if not tapped or self._thread in self._clock._resting:
            return None
        if sock is None or self._at is None or self._at[0] is not sock:
            return "the meter's reader is not waiting on its socket"
        port = self._at[1]
        if port not in self._sent:
            return "the fake's meter port has not taken the reader's connection"
        unread = self._sent[port] - self._taken.get(port, 0)
        return f"the meter's reader has {unread} frames to read" if unread else None


def virtual(monkeypatch, lag=None):
    """A comparison by ear (playback.hqp_ab) on a clock of its own: (the
    VClock, the MeterReads a fake's meter port counts into). hqp_ab and
    hqp_meter read their `time` from the clock; each Sitting waits on a
    VCondition and its thread is the clock's work from before it starts
    until `_run` returns; a call on its link is `asking`; the test's own
    join of that thread (hqp_ab.close, shutdown) moves the clock until the
    thread ends, by the join's own bound."""
    from playback import hqp_ab, hqp_benchmark, hqp_meter

    clock = VClock(lag)
    for module in (hqp_ab, hqp_meter):
        assert isinstance(module.time, types.ModuleType), f"{module.__name__} has no `time` module to stand in for"
        monkeypatch.setattr(module, "time", clock)
    reads = MeterReads(clock, hqp_meter.meter)
    clock.watch(reads)

    works: dict = {}
    start, run = hqp_ab.Sitting.start, hqp_ab.Sitting._run

    def started(sitting):
        sitting._cv = VCondition(clock)
        works[sitting] = work = clock.work("the sitting")
        start(sitting)
        join = sitting.thread.join

        def joined(timeout=None):
            if threading.current_thread() is not clock._driver:
                return join(timeout)
            clock.until(lambda: work.over, timeout)
            join(timeout if work.over else 0)
        sitting.thread.join = joined

    def ran(sitting):
        work = works.pop(sitting)
        work.runs()
        try:
            run(sitting)
        finally:
            work.ended()
    monkeypatch.setattr(hqp_ab.Sitting, "start", started)
    monkeypatch.setattr(hqp_ab.Sitting, "_run", ran)

    call = hqp_benchmark._Link.__call__

    def called(link, method, *args, **kwargs):
        with clock.asking(method):
            return call(link, method, *args, **kwargs)
    monkeypatch.setattr(hqp_benchmark._Link, "__call__", called)

    wait_on, came = hqp_meter.wait_on, hqp_meter.HqpMeter._came

    def waited(sock, event, timeout, waker):
        if event != selectors.EVENT_READ or timeout is not None:
            return wait_on(sock, event, timeout, waker)
        reads.waits(sock)       # the session's read of frames: no limit, ended by bytes or a stop
        try:
            return wait_on(sock, event, timeout, waker)
        finally:
            reads.woke()
            clock.lagged()

    def counted(meter, sock, at, sounds, hop):
        reads.took(sock, len(sounds))
        return came(meter, sock, at, sounds, hop)
    monkeypatch.setattr(hqp_meter, "wait_on", waited)
    monkeypatch.setattr(hqp_meter.HqpMeter, "_came", counted)
    return clock, reads
