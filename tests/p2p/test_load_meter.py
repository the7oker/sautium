from desktop.p2p import load_meter as lm


class Fake:
    """Injected clock + CPU counter: each `advance(dt, busy)` burns `busy`
    fraction of `cores` cores for dt seconds."""

    def __init__(self, cores=4):
        self.t = 1000.0
        self.cpu = 0.0
        self.cores = cores

    def advance(self, dt, busy):
        self.t += dt
        self.cpu += dt * busy * self.cores


def _meter(profile="standard", cores=4, switch=None):
    f = Fake(cores)
    m = lm.LoadMeter(profile, listening_switch=switch, cpu_seconds=lambda: f.cpu,
                     clock=lambda: f.t, cores=cores, mem_available_kib=lambda: 8 * 1024 * 1024)
    return m, f


def test_headroom_tracks_cpu_against_the_ceiling():
    m, f = _meter()
    assert m.headroom == 1.0 and m.dormant and m.announce_pace() == 1.0
    for _ in range(40):                       # 25 % busy of the machine = at the ceiling
        f.advance(2.0, 0.25); m.sample()
    assert abs(m.cpu_frac - 0.25) < 0.01
    assert m.headroom < 0.05 and not m.dormant
    assert 3.5 < m.announce_pace() <= 4.0
    for _ in range(40):
        f.advance(2.0, 0.0); m.sample()
    assert m.headroom > 0.95 and m.dormant


def test_lite_ceiling_is_lower():
    m, f = _meter("lite")
    for _ in range(40):
        f.advance(2.0, 0.15); m.sample()
    assert m.headroom < 0.05
    m2, f2 = _meter("standard")
    for _ in range(40):
        f2.advance(2.0, 0.15); m2.sample()
    assert m2.headroom > 0.35


def test_the_switch_halves_headroom_and_holds_mining_with_no_probe_and_no_lease():
    switch = lm.Listening()
    m, f = _meter(switch=switch)
    assert m.mining_hold() is None
    switch.set(True)
    assert m.playback_active and m.headroom == 0.5 and m.mining_hold() == "playback"
    assert m.announce_pace() == 2.0 * (1.0 + 3.0 * 0.5)      # not dormant while playing → 2×(1+1.5)
    # No lease: a listen of any length stays one until its stop says otherwise
    f.advance(3600.0, 0.0)
    m.sample()
    assert m.playback_active
    switch.set(False)
    assert not m.playback_active and m.headroom == 1.0


def test_subscribers_fire_only_on_band_or_flag_changes():
    m, f = _meter()
    seen = []
    m.subscribe(seen.append)
    for _ in range(5):
        f.advance(2.0, 0.0); m.sample()
    assert len(seen) == 1                      # the initial state once, then silence while idle
    for _ in range(40):
        f.advance(2.0, 0.25); m.sample()
    assert 4 <= len(seen) <= 13               # bands crossed on the way down, not one per sample
    assert seen[-1]["dormant"] is False and seen[-1]["headroom"] < 0.1
    n = len(seen)
    m._listening.set(True)
    m._notify_if_changed()
    assert len(seen) == n + 1 and seen[-1]["playback"] is True
    snap = m.snapshot()
    assert set(snap) >= {"profile", "ceiling", "cpu_frac", "mem_available_mib", "playback", "headroom", "dormant", "pace", "updated_at"}
    assert snap["mem_available_mib"] == 8 * 1024


def test_install_current_and_default_profile():
    assert lm.default_profile() in ("lite", "standard")
    m, _ = _meter()
    assert lm.install(m) is m and lm.current() is m


# ── the one switch: HQPlayer plays on this machine (LISTEN-YIELD-1) ─────────────

import asyncio
import threading
import time

import pytest

WAIT = 5.0


class _NoTimerCondition(threading.Condition):
    """The switch's condition, its waits counted: a wait with a timeout —
    a poll — fails the test, and every return is a wakeup."""

    def __init__(self):
        super().__init__()
        self.waits = 0
        self.wakeups = 0

    def wait(self, timeout=None):
        if timeout is not None:
            raise AssertionError(f"the hold waited with a timeout ({timeout}) — a poll")
        self.waits += 1
        try:
            return super().wait(None)
        finally:
            self.wakeups += 1


def _switch():
    s = lm.Listening()
    s._cond = _NoTimerCondition()
    return s


def _held(switch, **kw):
    """A thread held on the switch: returns (thread, result list)."""
    out = []
    t = threading.Thread(target=lambda: out.append(switch.hold(**kw)), daemon=True)
    t.start()
    return t, out


def _until(pred):
    deadline = time.monotonic() + WAIT
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return False


def test_a_hold_passes_at_once_while_nothing_plays_here():
    s = _switch()
    assert s.hold() is False and s._cond.waits == 0


def test_a_held_thread_goes_on_exactly_once_at_the_stop_and_never_polls(monkeypatch):
    s = _switch()
    s.set(True)
    said = []
    t, out = _held(s, on_wait=said.append)
    assert _until(lambda: s._cond.waits == 1)
    # While held nothing in the pause path sleeps or wakes: the stretch of a
    # listen passes with no wakeup
    monkeypatch.setattr(time, "sleep", lambda _s: pytest.fail("the pause path slept"))
    t.join(0.3)
    assert t.is_alive() and s._cond.wakeups == 0
    assert s.set(True) is False                   # no edge, nobody woken
    assert s._cond.wakeups == 0
    s.set(False)
    t.join(WAIT)
    assert out == [True] and s._cond.wakeups == 1 and said == [True, False]


def test_a_quick_pause_and_play_again_keeps_the_hold(monkeypatch):
    """A play again before the held thread looks: it looks, finds the music
    on, and waits on — one item never begins between."""
    s = _switch()
    s.set(True)
    t, out = _held(s)
    assert _until(lambda: s._cond.waits == 1)
    with s._cond:                                 # both edges before the waiter runs
        s._active = False
        s._cond.notify_all()
        s._active = True
    t.join(0.3)
    assert t.is_alive()
    s.set(False)
    t.join(WAIT)
    assert out == [True]


def test_its_own_stop_and_the_close_end_a_hold():
    s = _switch()
    s.set(True)
    stopped = threading.Event()
    t, out = _held(s, stop=stopped.is_set)
    assert _until(lambda: s._cond.waits == 1)
    stopped.set()
    s.interrupt()
    t.join(WAIT)
    assert out == [True]
    t2, out2 = _held(s)
    assert _until(lambda: s._cond.waits == 2)
    s.close()
    t2.join(WAIT)
    assert out2 == [True] and s.hold() is False   # closed: nothing waits from here on
    s.open()
    t3, out3 = _held(s)
    assert _until(lambda: s._cond.waits == 3)
    s.set(False)
    t3.join(WAIT)


def test_subscribers_hear_each_edge_once():
    s = _switch()
    heard = []
    s.subscribe(heard.append)
    s.set(True); s.set(True); s.set(False); s.set(False); s.set(True)
    assert heard == [True, False, True]
    s.unsubscribe(heard.append)
    s.set(False)
    assert heard == [True, False, True]


def test_tasks_on_two_loops_are_held_and_go_on_at_the_stop(monkeypatch):
    s = _switch()
    s.set(True)
    results = []

    def run_loop():
        async def held():
            async def no_sleep(*_a, **_k):
                pytest.fail("the pause path slept")
            monkeypatch.setattr(asyncio, "sleep", no_sleep)
            results.append(await s.hold_async())
        asyncio.run(held())

    loops = [threading.Thread(target=run_loop, daemon=True) for _ in range(2)]
    for t in loops:
        t.start()
    assert _until(lambda: len(s._async) == 2)
    s.set(False)
    for t in loops:
        t.join(WAIT)
    assert results == [True, True] and not s._async


def test_a_persons_request_ends_a_tasks_hold():
    s = _switch()
    s.set(True)

    async def run():
        page = asyncio.Event()
        held = asyncio.ensure_future(s.hold_async(until=page))
        await asyncio.sleep(0.05)
        assert not held.done()
        page.set()
        assert await asyncio.wait_for(held, WAIT) is True
        assert not s._async
        assert await s.hold_async(until=page) is False      # set before: no wait at all

    asyncio.run(run())


def test_the_meter_publishes_the_edge_at_once_not_at_its_next_sample():
    s = lm.Listening()
    m, _ = _meter(switch=s)
    m._interval = 3600.0                         # no sample would come in the test's time
    seen = []
    got = threading.Event()
    m.subscribe(lambda snap: (seen.append(snap["playback"]), got.set()))
    m.start()
    try:
        s.set(True)
        assert got.wait(WAIT) and seen[-1] is True
    finally:
        m.stop()


def test_a_task_looks_again_after_a_quick_pause_and_play_and_the_close_lets_it_go():
    s = _switch()
    s.set(True)
    out = []

    async def run():
        held = asyncio.ensure_future(s.hold_async())
        await asyncio.sleep(0.05)
        s.set(False); s.set(True)             # both edges before the task runs
        await asyncio.sleep(0.05)
        assert not held.done()
        s.close()
        out.append(await asyncio.wait_for(held, WAIT))

    asyncio.run(run())
    assert out == [True] and s.closed and not s._async
