"""The clock the comparison's tests run on (playback_clocks.VClock): it
stands still while anyone works, moves only to what is due, and a
participant that never comes to rest is a failure that names it."""

import asyncio
import random
import socket
import threading
import time

import pytest

import playback_clocks
from playback_clocks import MeterReads, VClock, VCondition


def _worker(clock, name, body):
    work = clock.work(name)

    def run():
        work.runs()
        try:
            body()
        finally:
            work.ended()
    threading.Thread(target=run, daemon=True, name=name).start()
    return work


def test_the_clock_stands_still_while_a_participant_works():
    clock = VClock()
    t0 = clock.time()
    seen = []

    def slow():
        clock.sleep(1.0)
        seen.append(("slow woke", clock.time() - t0))
        time.sleep(0.3)                 # at work by the real clock: nothing may move by it
        seen.append(("slow worked", clock.time() - t0))
        clock.sleep(2.0)
        seen.append(("slow woke", clock.time() - t0))

    def other():                        # due while the slow one works
        clock.sleep(1.5)
        seen.append(("other woke", clock.time() - t0))
    works = [_worker(clock, "the slow one", slow), _worker(clock, "the other", other)]
    began = time.monotonic()
    assert clock.until(lambda: all(w.over for w in works), 10)
    assert seen == [("slow woke", 1.0), ("slow worked", 1.0), ("other woke", 1.5), ("slow woke", 3.0)]
    assert clock.time() - t0 == 3.0 and time.monotonic() - began >= 0.3


def test_a_wait_that_runs_out_moves_the_clock_by_its_length_and_wakes_nobody():
    clock = VClock()
    t0 = clock.time()
    woke = []
    work = _worker(clock, "the sleeper", lambda: (clock.sleep(5.0), woke.append(clock.time() - t0)))
    assert not clock.until(lambda: work.over, 2.0)
    assert clock.time() - t0 == 2.0 and woke == []
    assert clock.until(lambda: work.over, 10) and woke == [5.0]


class _Ticks:
    """A source: a tick every `every` s, each told to a condition's waiters."""

    def __init__(self, clock, cv, every, log):
        self._clock, self._cv, self._every, self._log = clock, cv, every, log
        self._t0 = self._at = clock.time()
        self.count = 0

    def due(self):
        return self._at + self._every

    def fire(self, now):
        self._at = now
        with self._cv:
            self.count += 1
            self._log.append(("tick", now - self._t0))
            self._cv.notify_all()


def _a_listener_and_a_talker(lag):
    """A source's ticks, a thread that waits for them on a condition with a
    timeout of its own, and one that sleeps and notifies it: what each saw,
    by the clock."""
    clock = VClock(lag)
    t0 = clock.time()
    log = []
    cv = VCondition(clock)
    ticks = _Ticks(clock, cv, 0.5, log)
    clock.source(ticks)
    said = []

    def listener():
        with cv:
            while ticks.count < 12:
                told = cv.wait(0.375)
                log.append(("heard" if told else "ran out", clock.time() - t0, ticks.count, len(said)))

    def talker():
        for _ in range(5):
            clock.sleep(0.5625)
            with cv:
                said.append(clock.time() - t0)
                log.append(("said", said[-1]))
                cv.notify_all()
    works = [_worker(clock, "the listener", listener), _worker(clock, "the talker", talker)]
    assert clock.until(lambda: all(w.over for w in works), 60)
    return log


def test_a_thread_kept_from_running_moves_nothing():
    """The same world twice, the second with every thread stalled at random
    wherever it comes back from a wait and the driver between its steps:
    each saw the same things at the same moments of the clock."""
    rnd = random.Random(7)
    stalls = []

    def lag():
        if rnd.random() < 0.3:
            stalls.append(rnd.uniform(0.0, 0.05))
            time.sleep(stalls[-1])
    calm, stalled = _a_listener_and_a_talker(None), _a_listener_and_a_talker(lag)
    assert {what for what, *_ in calm} == {"tick", "said", "heard", "ran out"} and stalls
    assert stalled == calm


def test_a_participant_that_never_comes_to_rest_fails_the_wait_and_is_named():
    clock = VClock()
    let_go = threading.Event()
    asleep = _worker(clock, "the one asleep", lambda: clock.sleep(1.0))
    stuck = _worker(clock, "the one stuck", let_go.wait)
    clock.REST_S = 0.3
    try:
        with pytest.raises(AssertionError, match="not at rest after .* the one stuck is at work$"):
            clock.until(lambda: asleep.over, 10)
    finally:
        del clock.REST_S        # the class's again: the rest of this test is not to fail by the real clock
        let_go.set()
    assert clock.until(lambda: asleep.over and stuck.over, 10)


def test_an_asker_rests_only_while_the_fake_holds_its_answer():
    clock = VClock()
    t0 = clock.time()
    asked, answered = threading.Event(), threading.Event()
    seen = []

    def fake():
        asked.wait()
        clock.sleep(2.0, answer=True)
        answered.set()

    def asker():
        with clock.asking("pause"):
            asked.set()
            answered.wait()
        seen.append(clock.time() - t0)
    threading.Thread(target=fake, daemon=True).start()
    work = _worker(clock, "the asker", asker)
    assert clock.until(lambda: work.over, 10)
    assert seen == [2.0]


class _Meter:
    """What MeterReads reads of hqp_meter's meter."""

    def __init__(self):
        self._cond = threading.Condition()
        self._taps = {}
        self._sock = None


def test_the_meters_reader_rests_only_with_every_frame_sent_taken():
    clock = VClock()
    meter = _Meter()
    reads = MeterReads(clock, meter)
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    sock = socket.create_connection(srv.getsockname())
    theirs, (_, port) = srv.accept()
    try:
        assert reads.busy() is None                 # no tap: nobody reads its reads
        meter._taps["a sitting"] = print
        assert "not waiting on its socket" in reads.busy()
        meter._sock = sock
        reads.waits(sock)
        assert "has not taken the reader's connection" in reads.busy()
        reads.accepted(port)
        assert reads.busy() is None
        reads.sending(port, 7)
        assert reads.busy() == "the meter's reader has 7 frames to read"
        reads.woke()
        reads.took(sock, 4)                         # a read that ended inside a frame
        reads.waits(sock)
        assert reads.busy() == "the meter's reader has 3 frames to read"
        reads.woke()
        reads.took(sock, 3)
        assert "not waiting on its socket" in reads.busy()     # its taps are being told
        reads.waits(sock)
        assert reads.busy() is None
        meter._sock = None                          # the session stopped under it
        assert "not waiting on its socket" in reads.busy()
    finally:
        for s in (sock, theirs, srv):
            s.close()


def test_no_clocked_module_keeps_a_clock_of_its_own():
    """A test's clock stands in for a module's `time` name: a function
    imported from `time` by name, or `time.time` handed on as a value,
    would go on reading the wall beside it."""
    import importlib
    for name in playback_clocks.CLOCKED:
        with open(importlib.import_module(name).__file__) as source:
            assert playback_clocks.clock_escapes(source.read()) == [], name


# Where the playback road reads the wall clock, and why each is a "when"
# and never a moment compared with another (B-272): a duration is measured
# on the monotonic clock of the process that saw both its ends
# Each a "when" — or, B-285 O1, a span of minutes held against HQPlayer's
# own time: a VM's monotonic clock carries its rate error (WSL2 after the
# host slept: 4.9 % slow), which its time sync corrects on the wall alone.
WALL_READS = {
    "hqplayer_client": {"HQPlayerClient._outcome",       # CommandOutcome.at: a failed command's time of day
                        "HQPlayerClient.get_status"},     # TrackStatus.at: an HQPlayer 5's end with no take (span)
    "playback.base": {"new_id"},                          # an id, from the time
    # DLNA's position clock is the wall's by measurement: WSL2's monotonic
    # clock ran 4.9 % slow there (its own comment)
    "playback.dlna_backend": {"DlnaBackend._clock"},
    "playback.hqp_backend": {"HqpBackend._rate_notice_now"},   # the rate notice's `since`
    # build_s: the silence's start and HQPlayer's answer after it (span) —
    # a comparison's too, whose timing play dates the silence from its Play
    "playback.hqp_ab": {"Sitting._outwait", "Sitting._not_started"},
    "playback.hqp_benchmark": {"_outlast", "_outlasted", "_watch_build", "_end_read"},
    "playback.hqp_diagnostics": {"Attempt",              # Attempt.at: when it began, for a person
                                 "note_refused",          # the notice's `since`
                                 "read_log"},             # when HQPlayer's log was read
    "playback.hqp_link": {"_since_now"},                  # _Since.at: the moment a line names
    # a run's start_at/last_at: the meter's length of an entry no status saw move (span)
    "playback.hqp_meter": {"HqpMeter._came"},
    "routers.player": {"_now_iso"},                       # an Output scan's start and end, said
}


def test_the_playback_road_reads_the_wall_clock_only_for_when():
    """B-272: a build's length was the database's wall clock less this
    process's, and the diagnostics' windows were judged on `time.time()` —
    a step of the wall clock (the lab VM's time sync steps it back 1.3 s
    every 32 s) moved them. Every moment the road compares is monotonic;
    the wall is read only where a person is told when, or for the three
    spans of minutes held against HQPlayer's own time (B-285 O1: a step
    inside one moves it by that step, the monotonic rate by minutes), each
    named here —
    `time.time` and `datetime`'s now alike, and no module of the road takes
    a clock by another name (clock_escapes)."""
    import ast
    from pathlib import Path
    backend = Path(__file__).resolve().parent.parent / "backend"
    road = playback_clocks.CLOCKED + ("playback.hqp_benchmark", "streaming.proxy", "routers.player")

    def wall(call):
        f = call.func
        if not isinstance(f, ast.Attribute):
            return False
        if f.attr in ("time", "time_ns"):
            return isinstance(f.value, ast.Name) and f.value.id == "time"
        return f.attr in ("now", "utcnow", "today") and (
            isinstance(f.value, ast.Name) and f.value.id in ("datetime", "date")
            or isinstance(f.value, ast.Attribute) and f.value.attr in ("datetime", "date"))
    found: dict = {}
    for name in road:
        source = (backend / (name.replace(".", "/") + ".py")).read_text(encoding="utf-8")
        assert playback_clocks.clock_escapes(source) == [], name

        def visit(node, scope, name=name):
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    visit(child, scope + [child.name])
                    continue
                if isinstance(child, ast.Call) and wall(child):
                    found.setdefault(name, set()).add(".".join(scope))
                visit(child, scope)
        visit(ast.parse(source), [])
    assert found == WALL_READS


def test_what_is_set_for_later_comes_at_its_time_by_the_clock_however_the_time_passed():
    """A jump runs what it passes before it returns, and brings what is
    still to come that much nearer by the wall — a test may jump part of
    the way and wait out the rest. Read off the timer a jump re-arms: no
    second is waited here."""
    clock, came = playback_clocks.JumpClock(), []
    clock.later(50.0, lambda: came.append("near"))
    clock.later(600.0, lambda: came.append("far"))
    clock.jump(40.0)
    assert came == []
    with clock._lock:
        left = sorted(entry[2].interval for entry in clock._due)
    assert 9.0 < left[0] <= 10.0 and 559.0 < left[1] <= 560.0
    clock.jump(10.0)
    assert came == ["near"]
    clock.jump(600.0)
    assert came == ["near", "far"]
    clock.later(600.0, lambda: came.append("never"))
    clock.close()
    clock.jump(600.0)
    assert came == ["near", "far"]


# -- the jump clock moved by the test's waits (playback_clocks.World.until) -------------------

class _Due:
    """A party of the world with a time of its own: due at `at`, busy while
    `working`, its happening counted."""

    def __init__(self, at, step=None):
        self.at, self._step, self.working, self.fired = at, step, False, []

    def busy(self):
        return "at work" if self.working else None

    def due(self):
        return self.at

    def step(self):
        return self._step

    def fire(self):
        self.fired.append(self.at)
        self.at = None


@pytest.fixture
def world(monkeypatch):
    """A world with nothing of HQPlayer in it; `jumps` the clock's jumps, in
    order — what the driver moved, never the wall that ran under it."""
    w = playback_clocks.World(playback_clocks.JumpClock(), playback_clocks.Reactions())
    w.reactions.install(monkeypatch)
    w.parts.remove(w.meter)
    w.jumps = []
    jump = w.clock.jump

    def recorded(seconds):
        w.jumps.append(seconds)
        jump(seconds)
    w.clock.jump = recorded
    yield w
    w.clock.close()


def test_a_wait_moves_the_clock_to_what_is_due_and_no_further(world):
    t0 = world.clock.monotonic()
    part = _Due(t0 + 7.0)
    world.parts.append(part)
    started = time.monotonic()
    assert world.until(lambda: part.fired, 30.0)
    assert part.fired == [t0 + 7.0] and sum(world.jumps) <= 7.0
    assert time.monotonic() - started < 1.0, "seven seconds of the clock cost the wall seconds"


def test_the_clock_stands_still_while_a_thread_of_the_world_runs(world):
    t0 = world.clock.monotonic()
    part = _Due(t0 + 5.0)
    world.parts.append(part)
    go = threading.Event()
    worker = threading.Thread(target=go.wait, args=(5,), name="a reaction", daemon=True)
    worker.start()
    # A thread the ledger counts is work: the clock moves with the wall alone
    assert not world.until(lambda: part.fired, 0.3)
    assert part.fired == [] and world.clock.monotonic() - t0 < 1.0
    go.set()
    worker.join(5)
    assert world.until(lambda: part.fired, 30.0)


def test_a_party_at_work_holds_the_clock(world):
    t0 = world.clock.monotonic()
    part = _Due(t0 + 5.0)
    part.working = True
    world.parts.append(part)
    assert not world.until(lambda: part.fired, 0.3)
    part.working = False
    assert world.until(lambda: part.fired, 30.0)


def test_a_wait_with_nothing_due_ends_at_its_bound_by_the_clock(world):
    t0 = world.clock.monotonic()
    started = time.monotonic()
    assert not world.until(lambda: False, 60.0)
    assert world.clock.monotonic() - t0 >= 60.0 and 59.0 < sum(world.jumps) <= 60.0
    assert time.monotonic() - started < 1.0
    world.passes(2.5)
    assert world.clock.monotonic() - t0 >= 62.5


def test_a_party_with_a_step_moves_the_clock_in_steps_no_longer(world):
    meter = _Due(None, step=0.05)
    world.parts.append(meter)
    world.passes(0.5)
    moved = [j for j in world.jumps if j > 0]
    assert len(moved) >= 9 and max(moved) <= 0.05 + 1e-9


def test_a_fake_is_told_of_a_jump_before_what_was_set_for_later_runs(world):
    order = []
    world.clock.told_first.append(lambda: order.append("told"))
    world.clock.later(2.0, lambda: order.append("later"))
    world.passes(3.0)
    assert order[:2] == ["told", "later"]


def test_a_task_the_test_lets_go_is_at_work_before_its_loop_runs_it_on():
    """Stage.held (B-337): a task held at the test's gate rests until the
    test lets it go, and is at work from that moment — though its loop,
    busy or not yet scheduled, has not run it on: a rest judged there
    stepped the clock past the load the test had just let go."""
    stage = playback_clocks.Stage()
    loop = asyncio.new_event_loop()
    runs = threading.Thread(target=loop.run_forever, daemon=True, name="a stage's loop")
    runs.start()
    gate, busy, free = threading.Event(), threading.Event(), threading.Event()

    async def load():
        with stage.held(gate):
            await asyncio.get_running_loop().run_in_executor(None, gate.wait, 10)

    try:
        stage.run_coroutine_threadsafe(load(), loop)
        stage.rest(5.0)
        assert stage.busy() == [], "held at the gate: at rest"
        loop.call_soon_threadsafe(lambda: (busy.set(), free.wait(10)))
        assert busy.wait(5)
        gate.set()
        assert [w.rsplit(".", 1)[-1] for w in stage.busy()] == ["load"], (
            "let go, the load is at work before its loop runs it on")
        free.set()
        stage.rest(5.0)
    finally:
        free.set()
        gate.set()
        loop.call_soon_threadsafe(loop.stop)
        runs.join(10)
        loop.close()
