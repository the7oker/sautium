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

import contextlib
import selectors
import socket
import threading
import time as _time
import types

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

    def __init__(self):
        self._cv = threading.Condition()
        self._flag = False
        self._held = 0
        self.idle = False       # the poller is at its wait
        self.passes = 0         # passes ended (waits entered)

    # the Event the poller knows
    def set(self) -> None:
        with self._cv:
            self._flag = True
            self._cv.notify_all()

    def clear(self) -> None:
        with self._cv:
            self._flag = False

    def is_set(self) -> bool:
        return self._flag

    def wait(self, timeout=None) -> bool:
        pulse.beat()        # a pass ended
        with self._cv:
            self.idle = True
            self.passes += 1
            self._cv.notify_all()
            deadline = None if timeout is None else _real_monotonic() + timeout
            while not self._flag:
                if self._held or deadline is None:
                    self._cv.wait()
                else:
                    left = deadline - _real_monotonic()
                    if left <= 0:
                        break
                    self._cv.wait(left)
            self.idle = False
            return self._flag

    # the test's side
    def hold(self, timeout: float = 30.0) -> None:
        """No read by the interval from here on; returns with the poller at
        its wait (a pass under way is let end)."""
        with self._cv:
            self._held += 1
            self._cv.notify_all()
            if not self._cv.wait_for(lambda: self.idle and not self._flag, timeout):
                raise AssertionError("the poller did not come to rest")

    def release(self) -> None:
        with self._cv:
            self._held -= 1
            self._cv.notify_all()

    def read(self, timeout: float = 30.0) -> None:
        """One pass of the poller, whole."""
        with self._cv:
            if not self._cv.wait_for(lambda: self.idle and not self._flag, timeout):
                raise AssertionError("the poller did not come to rest")
            before = self.passes
            self._flag = True
            self._cv.notify_all()
            if not self._cv.wait_for(lambda: self.passes > before and self.idle and not self._flag, timeout):
                raise AssertionError("the poller's read did not end")


class Reactions:
    """The threads started since `mark()`, so a test that gives reads can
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
                "preview-fetch", "hqp-owed")

    def __init__(self):
        self._lock = threading.Lock()
        self._live: dict = {}
        self._serial = 0
        self._start = None

    def install(self, monkeypatch) -> None:
        reactions, start = self, threading.Thread.start

        def started(thread):
            if not isinstance(thread, threading.Timer) and not any(n in thread.name for n in self.LIVES_ON):
                run = thread.run

                def ran():
                    try:
                        run()
                    finally:
                        with reactions._lock:
                            reactions._live.pop(thread, None)
                        pulse.beat()
                thread.run = ran
                with reactions._lock:
                    reactions._serial += 1
                    reactions._live[thread] = reactions._serial
            return start(thread)
        monkeypatch.setattr(threading.Thread, "start", started)

    def mark(self) -> int:
        with self._lock:
            return self._serial

    def since(self, mark: int, but=()) -> list:
        with self._lock:
            return [t for t, n in self._live.items() if n > mark and not any(part in t.name for part in but)]

    def ended(self, mark: int = 0, timeout: float = 10.0, *, but=()) -> None:
        """Every thread started since `mark` (0: in this test) has ended —
        or the test fails naming the ones that have not: a read whose
        reaction never ends is not one to step past. `but`: names the test
        keeps waiting by design."""
        if not pulse.wait(lambda: not self.since(mark, but), timeout):
            raise AssertionError("still running after a read: "
                                 + ", ".join(sorted(t.name for t in self.since(mark, but))))


# -- the playback modules' clock, moved by the test --------------------------------------------

class JumpClock:
    """`time` to the modules it is put into: the real clock plus what the
    test jumped. `time()` and `monotonic()` move together; everything else
    is the real module's. A window the product measures (an attempt's
    watch, an advance's deadline, a build limit) is passed by a jump of its
    own length — read by the product's own comparison, never shortened.

    A jump does not wake a sleeper: a thread already in `wait(t)` wakes at
    its real `t` and reads the jumped time then. The poller is woken by a
    read the test gives; `woken` names what else a jump notifies."""

    def __init__(self):
        self._lock = threading.Lock()
        self._ahead = 0.0
        self.woken: list = []       # callables a jump calls: a fake's silence that ends by the clock
        self._due: list = []        # [when by this clock, what to run, its real timer]: later()

    def __getattr__(self, name):
        return getattr(_time, name)

    # Read through the module at each call: a test that patches time.time
    # itself still decides it
    def time(self) -> float:
        return _time.time() + self._ahead

    def monotonic(self) -> float:
        return _time.monotonic() + self._ahead

    def jump(self, seconds: float) -> None:
        assert seconds >= 0, "the clock only moves on"
        with self._lock:
            self._ahead += seconds
            now = self.monotonic()
            due = sorted((e for e in self._due if e[0] <= now), key=lambda e: e[0])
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
        entry[2] = threading.Timer(seconds, self._run, args=(entry,))
        entry[2].daemon = True
        with self._lock:
            self._due.append(entry)
        entry[2].start()
        return lambda: self._take(entry)

    def _take(self, entry) -> bool:
        with self._lock:
            if entry not in self._due:
                return False
            self._due.remove(entry)
        entry[2].cancel()
        return True

    def _run(self, entry) -> None:
        if self._take(entry):
            entry[1]()

    @property
    def ahead(self) -> float:
        return self._ahead

    def install(self, monkeypatch, *modules) -> None:
        for module in modules:
            assert isinstance(getattr(module, "time", None), types.ModuleType) or isinstance(
                getattr(module, "time", None), JumpClock), f"{module.__name__} has no `time` module to stand in for"
            monkeypatch.setattr(module, "time", self)


def time_names_imported(source: str) -> list:
    """The names a module's source imports FROM `time` — the jump clock
    stands in for the module's `time`, so a function imported by name
    would keep the real clock."""
    import ast
    return [alias.name for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.ImportFrom) and node.module == "time" for alias in node.names]


# -- one test's world ---------------------------------------------------------------------------

class World:
    """What `wire` gives a test: the clock its playback modules read, the
    pollers of the HQPlayer backends made in it, and the threads started in
    it. `reads(n)` is n seconds of a playing HQPlayer as the node meets
    them — the clock a second on, one whole pass of each poller, what the
    pass set off ended — with no second waited. Not for a test that keeps a
    thread of its own waiting (behind a gate, for a stream): the reads wait
    for every thread started in the test to end."""

    def __init__(self, clock: JumpClock, reactions: Reactions):
        self.clock, self.reactions = clock, reactions
        self._wakes: list = []      # (backend, its StepEvent), as made
        # Names (parts) of threads the test keeps waiting by design — a tap
        # behind an answer HQPlayer owes: the reads go on beside them
        self.parked: set = set()

    def pollers(self) -> list:
        """The wakes of the backends whose poller runs."""
        return [wake for backend, wake in self._wakes
                if getattr(backend, "_running", False) and backend._thread is not None and backend._thread.is_alive()]

    @contextlib.contextmanager
    def stepping(self):
        """The pollers read only when given a read (or woken by the node
        itself), from here to the block's end."""
        held = self.pollers()
        for wake in held:
            wake.hold()
        try:
            yield self
        finally:
            for wake in held:
                wake.release()

    def reads(self, n: int = 1, *, seconds: float = 1.0) -> None:
        assert self.pollers(), "no poller runs: nothing reads HQPlayer"
        with self.stepping():
            for _ in range(n):
                # What is under way ends first — a start's thread, a
                # re-mirror: the clock moved under it would count seconds
                # of its milliseconds
                self.reactions.ended(but=self.parked)
                if seconds:
                    self.clock.jump(seconds)
                for wake in self.pollers():
                    wake.read()
                self.reactions.ended(but=self.parked)


def wire(monkeypatch) -> World:
    """Called by the fixture that makes a test's fake HQPlayer: every
    HqpBackend made in the test wakes its poller through a StepEvent, the
    manager's status pushes and the threads' ends beat the pulse, and the
    playback modules read the test's clock (the real one until it jumps)."""
    import hqplayer_client
    from playback import base, dlna_backend, hqp_backend, hqp_diagnostics, hqp_link, hqp_meter, manager

    world = World(JumpClock(), Reactions())
    world.clock.install(monkeypatch, base, dlna_backend, hqp_backend, hqp_diagnostics, hqp_link, hqp_meter,
                        hqplayer_client)
    world.reactions.install(monkeypatch)

    made = hqp_backend.HqpBackend.__init__

    def init(self, *args, **kwargs):
        made(self, *args, **kwargs)
        self._wake = StepEvent()
        world._wakes.append((self, self._wake))
    monkeypatch.setattr(hqp_backend.HqpBackend, "__init__", init)

    push = manager.PlaybackManager._push_status

    def pushed(self, *args, **kwargs):
        try:
            return push(self, *args, **kwargs)
        finally:
            pulse.beat()
    monkeypatch.setattr(manager.PlaybackManager, "_push_status", pushed)
    return world
