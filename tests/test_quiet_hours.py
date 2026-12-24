"""Quiet hours and the background's share (QUIET-PI-1, B-291).

- The hours (load_meter.QuietHours): one thread that sleeps to their next
  boundary on the test's clock — a pass at 22:59 runs, at 23:00 it holds at
  its next seam and says until when, at 08:00 the boundary's one wake lets it
  go; a person's hold in them does not wait; a change of the setting wakes
  the thread at once.
- The switch's reasons (load_meter.Listening): a hold of the heavy class
  waits for the music or the hours, says which, and says it again when the
  reason changes; `active` stays the music's.
- Which hold sites are heavy: every reference to the switch in the tree is
  classified here, and a new one is a failure until it is.
- The share (hardware_profile.into_the_share): a background thread's CPUs
  are half of the process's at nice 19, and every thread and process it makes
  after has them; a person's thread made after keeps every CPU at nice 0;
  numpy's BLAS does one thread of work. In a process of its own.
- The settings: the row's route, its state, the hours said for a launcher's
  process, which reads them back."""

import ast
import ctypes
import json
import logging
import os
import queue
import subprocess
import sys
import textwrap
import threading
import time
import types
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

REPO = Path(__file__).resolve().parent.parent
BACKEND = REPO / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from desktop.p2p import load_meter  # noqa: E402
from playback_clocks import JumpClock, StepEvent  # noqa: E402

WAIT = 5.0
QUIET_LINE = "Waits for the quiet hours to end at 08:00"


def _until(pred, timeout=WAIT) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return False


def _utc(*a) -> float:
    return datetime(*a, tzinfo=timezone.utc).timestamp()


# ── the hours on the test's clock ────────────────────────────────────────────

class _Night:
    """The hours' thread on a jump clock, its wake the test's StepEvent: the
    boundary comes only when the clock is moved to it and its due wait woken."""

    def __init__(self, monkeypatch, window):
        # The wall's sets are the test's, as the clock is: the lab VM's time
        # sync set the wall by a second and more every ~34 s on a crowded
        # lab, and its word woke the thread once more (trial-stack2,
        # trial-stack3: passes 3 where 2), or a boundary was due a second
        # later than the jump to it said (the thread held past 08:00)
        self.clock = JumpClock(steady_wall=True)
        self.clock.install(monkeypatch, load_meter)
        self.switch = load_meter.Listening()
        self.window = window
        self.stepped = []
        self.hours = load_meter.QuietHours(read=lambda: self.window, switch=self.switch,
                                           clock_steps=self._clock_steps)
        self.step = StepEvent(self.clock)
        self.hours._wake = self.step

    def _clock_steps(self, fn):
        self.stepped.append(fn)
        return lambda: self.stepped.remove(fn)

    def tell_steps(self) -> None:
        for fn in list(self.stepped):
            fn()

    def to(self, hour: int, minute: int = 0) -> None:
        """The clock on to the next hh:mm UTC; the thread woken if its
        boundary came, and at rest again."""
        now = self.clock.time()
        day = datetime.fromtimestamp(now, timezone.utc).date()
        at = _utc(day.year, day.month, day.day, hour, minute)
        if at <= now:
            at += 86400
        self.clock.jump(at - now)
        if self.hours._thread is not None:
            # A boundary at hh:mm is due by the wait's own reading, taken a
            # moment after the thread read the time: moved on to it
            # (read once: a second read is later, and its jump may go back)
            due = self.step.due()
            left = None if due is None else due - self.clock.monotonic()
            if left is not None and 0 < left < 1.0:
                self.clock.jump(left)
            self.step.wake_if_due(self.clock.monotonic())
            self.step.rest()

    def hhmm(self) -> str:
        return datetime.fromtimestamp(self.clock.time(), timezone.utc).strftime("%H:%M")


class _Pass:
    """A heavy pass: an item when the test gives one, each after its seam."""

    def __init__(self, switch, night):
        self.items, self.done, self.lines = queue.Queue(), [], []
        self.thread = threading.Thread(target=self._run, args=(switch, night), daemon=True)
        self.thread.start()

    def _run(self, switch, night):
        while (item := self.items.get()) is not None:
            switch.hold(quiet=True, on_line=self.lines.append)
            self.done.append((item, night.hhmm()))


@pytest.fixture
def night(monkeypatch):
    made = []

    def make(window=load_meter.Window(23, 9, "UTC")):
        n = _Night(monkeypatch, window)
        made.append(n)
        return n
    yield make
    for n in made:
        n.switch.close()
        n.hours.stop()


def test_a_pass_runs_at_2259_holds_from_2300_and_goes_on_at_0800_at_the_boundarys_one_wake(night):
    n = night()
    n.to(22, 59)
    n.hours.start()
    n.step.rest()
    assert not n.switch.quiet and n.step.passes == 1
    p = _Pass(n.switch, n)
    p.items.put(1)
    assert _until(lambda: p.done == [(1, "22:59")]) and p.lines == []

    n.to(23, 0)
    assert n.switch.quiet and n.step.passes == 2
    p.items.put(2)
    assert _until(lambda: p.lines == [QUIET_LINE])
    assert not _until(lambda: len(p.done) > 1, timeout=0.3)      # held at its seam

    # A person's search at 23:30: its work holds for nothing heavy
    n.to(23, 30)
    assert n.step.passes == 2                                     # not a boundary: no wake
    assert n.switch.hold() is False and not n.switch.holds()
    assert n.switch.holds(quiet=True) and not n.switch.active    # the music's readers see none
    assert len(p.done) == 1

    n.to(8, 0)
    assert _until(lambda: p.done == [(1, "22:59"), (2, "08:00")])
    assert not n.switch.quiet
    # One wait to each boundary, nothing between: the start, 23:00, 08:00
    assert n.step.passes == 3
    assert n.step.deadline == pytest.approx(n.clock.monotonic() + 15 * 3600, abs=1)
    p.items.put(None)


def test_a_start_inside_the_hours_holds_the_first_seam_and_waits_to_their_end(night):
    """A backend started at 02:00: the hours are set before start() returns."""
    n = night()
    n.to(2, 0)
    n.hours.start()
    assert n.switch.quiet and n.switch.wait_line(quiet=True) == QUIET_LINE
    n.step.rest()
    assert n.step.deadline == pytest.approx(n.clock.monotonic() + 6 * 3600, abs=1)


def test_a_change_of_the_setting_wakes_the_thread_at_once(night):
    n = night()
    n.to(1, 0)
    n.hours.start()
    p = _Pass(n.switch, n)
    p.items.put(1)
    assert _until(lambda: p.lines == [QUIET_LINE])
    n.window = None                                               # switched off
    n.hours.changed()
    assert _until(lambda: p.done == [(1, "01:00")]) and not n.switch.quiet
    n.step.rest()
    assert n.step.deadline is None                                # off: only a change wakes it
    n.window = load_meter.Window(0, 3, "UTC")                     # on again, ending at 03:00
    n.hours.changed()
    assert _until(lambda: n.switch.wait_line(quiet=True) == "Waits for the quiet hours to end at 03:00")
    p.items.put(None)


def test_a_step_of_the_wall_clock_wakes_the_thread_to_read_the_hours_again(night):
    """A Pi with no RTC battery boots on the clock its last shutdown wrote —
    00:03, inside the hours — and NTP steps it to 09:05: the kernel's word
    wakes the thread, which would else hold the night's work until 08:00 by
    the monotonic clock, 17:00 by the real one."""
    n = night()
    n.to(0, 3)
    n.hours.start()
    n.step.rest()
    assert n.switch.quiet and n.step.passes == 1
    read = last = n.clock.time() - n.clock.monotonic()
    n.clock.jump(0.004, monotonic=0)                    # a hypervisor's resync: no step
    read, last = load_meter._heard_set(read, last, n.tell_steps)
    n.step.wake_if_due(n.clock.monotonic())
    assert n.step.passes == 1
    n.clock.jump(9 * 3600 + 2 * 60, monotonic=0)        # the step: the wall alone
    n.step.wake_if_due(n.clock.monotonic())
    assert n.switch.quiet and n.step.passes == 1        # nothing by the monotonic clock
    load_meter._heard_set(read, last, n.tell_steps)
    n.step.rest()
    assert not n.switch.quiet and n.step.passes == 2
    assert n.step.deadline == pytest.approx(n.clock.monotonic() + (23 * 60 - 9 * 60 - 5) * 60, abs=1)
    n.hours.stop()
    assert n.stepped == []


def test_a_vms_time_sync_sets_add_up_to_a_step_said_at_debug(night, caplog):
    """B-525: a VM's time sync sets the wall every ~34 s by up to seconds
    while its monotonic clock runs slow. No set alone is a step — no wake,
    no word at info — but they add up from the waiters' last read, and the
    sum that reaches CLOCK_STEP_S wakes them: a wait to 08:00 held through a
    night of sets lands within CLOCK_STEP_S of it, never the night's drift
    late. A set of CLOCK_STEP_S or more alone is said at info."""
    caplog.set_level(logging.DEBUG, logger=load_meter.logger.name)
    n = night()
    n.to(0, 3)
    n.hours.start()
    n.step.rest()
    assert n.switch.quiet and n.step.passes == 1
    read = last = n.clock.time() - n.clock.monotonic()
    sets = 0
    while True:
        n.clock.jump(34 + 1.9, monotonic=34)            # 34 s by the monotonic clock, the wall set +1.9 s
        sets += 1
        read, last = load_meter._heard_set(read, last, n.tell_steps)
        n.step.wake_if_due(n.clock.monotonic())
        n.step.rest()
        if n.step.passes > 1:
            break
        assert sets * 1.9 < load_meter.CLOCK_STEP_S
    assert sets * 1.9 >= load_meter.CLOCK_STEP_S        # woken by the sum, once
    assert n.step.passes == 2 and n.switch.quiet
    assert "the wall clock's sets came to" in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.INFO and "wall clock" in r.getMessage()]
    n.clock.jump(load_meter.CLOCK_STEP_S + 1, monotonic=0)     # a hand's set of the clock
    load_meter._heard_set(read, last, n.tell_steps)
    n.step.rest()
    assert n.step.passes == 3
    assert [r.levelno for r in caplog.records if "the wall clock was set by +31 s" in r.getMessage()] == [logging.INFO]
    n.hours.stop()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the kernel's clock-set word is Linux's")
def test_the_kernel_is_asked_to_say_when_the_wall_clock_is_set():
    """The watcher's timer: CLOCK_REALTIME, armed absolute with
    TFD_TIMER_CANCEL_ON_SET (settime flags 3), whose read fails with
    ECANCELED at a set of the clock — setting it is the root's alone."""
    hours = load_meter.QuietHours(read=lambda: None, switch=load_meter.Listening())      # the node's hours: the kernel's
    hours.start()
    assert hours.changed in load_meter._clock_subs
    hours.stop()
    assert hours.changed not in load_meter._clock_subs
    off = load_meter.on_clock_step(lambda: None)
    try:
        def armed():
            for fd in os.listdir("/proc/self/fdinfo"):
                try:
                    info = open(f"/proc/self/fdinfo/{fd}").read()
                except OSError:
                    continue
                if "clockid: 0" in info and "settime flags: 03" in info:
                    return True
            return False
        assert _until(armed)
        assert load_meter._clock_thread.is_alive()
    finally:
        off()


class _Powrprof:
    """Windows' power manager as far as a registration goes: it calls what it
    was given, on a thread of its own."""

    def __init__(self, refused=0):
        self.word, outer = None, self

        def register(flags, params, handle):
            assert flags == 2                       # DEVICE_NOTIFY_CALLBACK: no window
            outer.word = params._obj
            return refused
        self.PowerRegisterSuspendResumeNotification = register

    def says(self, event):
        t = threading.Thread(target=lambda: self.word.Callback(None, event, None))
        t.start()
        t.join(5)


class _IOKit:
    """macOS' IOKit and CoreFoundation in one: the run loop says `messages`
    and ends."""

    def __init__(self, *messages, root=77):
        self.allowed, word = [], []
        self.IORegisterForSystemPower = lambda refcon, port, said, notifier: word.append(said) or root
        self.IOAllowPowerChange = lambda port, argument: self.allowed.append((port, argument))
        self.IONotificationPortGetRunLoopSource = lambda port: 1
        self.CFRunLoopGetCurrent = lambda: 1
        self.sources = []
        self.CFRunLoopAddSource = lambda *a: self.sources.append(a)
        self.CFRunLoopRun = lambda: [word[0](None, 0, message, argument) for message, argument in messages]


def _closed_from_2330_to_0830(night):
    """The hours' thread on a laptop closed at 23:30 and opened at 08:30: its
    wait counted none of it."""
    n = night()
    n.to(23, 30)
    n.hours.start()
    n.step.rest()
    n.clock.jump(9 * 3600, monotonic=0)
    n.step.wake_if_due(n.clock.monotonic())
    assert n.switch.quiet and n.step.passes == 1        # held, and 8.5 h of waking time still to wait
    return n


def test_a_windows_laptop_that_slept_through_the_hours_end_reads_them_at_its_resume(night, monkeypatch):
    """H2 of PRECHECK-1: on Windows and macOS nothing woke the wait: an
    analysis held for 08:00 stood until about 17:00."""
    n = _closed_from_2330_to_0830(night)
    monkeypatch.setattr(load_meter, "_clock_subs", [n.hours.changed])
    power = _Powrprof()
    kept = load_meter._hear_resumes(power, ctypes.CFUNCTYPE)
    assert kept[0] is power.word
    power.says(0x4)                                     # PBT_APMSUSPEND: going to sleep
    power.says(0x7)                                     # PBT_APMRESUMESUSPEND: the person is there, said after
    assert n.step.passes == 1
    power.says(0x12)
    n.step.rest()
    assert not n.switch.quiet and n.step.passes == 2


def test_a_mac_that_slept_through_the_hours_end_reads_them_at_its_wake(night, monkeypatch):
    """The two messages before a sleep are answered: unanswered, each holds
    the Mac's sleep for 30 s."""
    n = _closed_from_2330_to_0830(night)
    monkeypatch.setattr(load_meter, "_clock_subs", [n.hours.changed])
    monkeypatch.setattr(ctypes.c_void_p, "in_dll", lambda lib, name: name, raising=False)
    mac = _IOKit((0xE0000270, 5), (0xE0000280, 6), (0xE0000320, 0), (0xE0000300, 0))
    load_meter._watch_wakes(mac, mac)
    assert mac.allowed == [(77, 5), (77, 6)] and mac.sources == [(1, 1, "kCFRunLoopCommonModes")]
    n.step.rest()
    assert not n.switch.quiet and n.step.passes == 2


@pytest.mark.parametrize("platform, listens", [("win32", "_hear_resumes"), ("darwin", "_watch_wakes"),
                                               ("linux", "_watch_clock_steps")])
def test_each_system_is_asked_once_a_process(monkeypatch, platform, listens):
    heard = []
    monkeypatch.setattr(load_meter.sys, "platform", platform)
    for name in ("_hear_resumes", "_watch_wakes", "_watch_clock_steps"):
        monkeypatch.setattr(load_meter, name, lambda *a, name=name: heard.append(name) or (1, 2))
    monkeypatch.setattr(ctypes, "WinDLL", lambda name: name, raising=False)
    monkeypatch.setattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE, raising=False)
    for name, value in (("_clock_subs", []), ("_clock_thread", None), ("_resume_word", None)):
        monkeypatch.setattr(load_meter, name, value)
    offs = [load_meter.on_clock_step(lambda: None) for _ in range(3)]
    assert _until(lambda: heard) and heard == [listens]
    for off in offs:
        off()
    assert load_meter._clock_subs == []


def test_a_system_that_refuses_its_word_is_said(caplog):
    load_meter._hear_resumes(_Powrprof(refused=87), ctypes.CFUNCTYPE)
    mac = _IOKit(root=0)
    load_meter._watch_wakes(mac, mac)
    assert "Windows gives no word of its resumes (error 87)" in caplog.text
    assert "macOS gives no word of its wakes" in caplog.text and mac.sources == []


def test_the_hours_end_on_their_own_clock_in_the_persons_zone(night):
    """Kyiv's 23:00–08:00 is 21:00–06:00 UTC in December; the line says Kyiv's 08:00."""
    n = night(load_meter.Window(23, 9, "Europe/Kyiv"))
    n.to(21, 30)
    n.hours.start()
    assert n.switch.wait_line(quiet=True) == QUIET_LINE


@pytest.mark.parametrize("night_of, ends_after", [
    ((2026, 10, 24), 10 * 3600),        # the clocks go back at 04:00: 23:00–08:00 lasts ten hours
    ((2026, 3, 28), 8 * 3600),          # they go forward at 03:00: eight
])
def test_the_hours_end_at_their_hour_of_the_clock_the_night_the_clocks_change(night_of, ends_after):
    """"Ends at 08:00" is 08:00 on the bedroom's clock; the dumps' window
    keeps its elapsed length ("Stays open 4 hours")."""
    from zoneinfo import ZoneInfo
    kyiv = ZoneInfo("Europe/Kyiv")
    starts = datetime(*night_of, 23, tzinfo=kyiv).timestamp()
    hours = load_meter.Window(23, 9, "Europe/Kyiv", ends_by_clock=True)
    start, end = hours.around(starts + 60)
    assert start == starts and end - start == ends_after
    assert datetime.fromtimestamp(end, kyiv).hour == 8 and hours.clock(end) == "08:00"
    assert load_meter.Window(23, 9, "Europe/Kyiv").around(starts + 60) == (starts, starts + 9 * 3600)


# ── the switch's two reasons ─────────────────────────────────────────────────

def _held(switch, **kw):
    lines, waits = [], []
    t = threading.Thread(target=lambda: waits.append(switch.hold(on_line=lines.append, **kw)), daemon=True)
    t.start()
    return t, lines, waits


def test_a_heavy_hold_says_its_reason_and_says_it_again_when_the_reason_changes():
    switch = load_meter.Listening()
    switch.set_quiet("08:00")
    t, lines, waits = _held(switch, quiet=True)
    assert _until(lambda: lines == [QUIET_LINE])
    switch.set(True)                                    # the person plays at night
    assert _until(lambda: lines == [QUIET_LINE, load_meter.LISTENING_WAIT])
    switch.set_quiet(None)                              # 08:00, the music still on
    assert not _until(lambda: waits, timeout=0.3)
    switch.set(False)
    t.join(WAIT)
    assert waits == [True] and lines == [QUIET_LINE, load_meter.LISTENING_WAIT]


def test_the_music_ending_inside_the_hours_says_the_hours():
    switch = load_meter.Listening()
    switch.set(True)
    t, lines, waits = _held(switch, quiet=True)
    assert _until(lambda: lines == [load_meter.LISTENING_WAIT])
    switch.set_quiet("08:00")
    switch.set(False)
    assert _until(lambda: lines == [load_meter.LISTENING_WAIT, QUIET_LINE])
    switch.set_quiet(None)
    t.join(WAIT)
    assert waits == [True]


def test_a_hold_of_the_musics_class_never_waits_for_the_hours_and_the_meter_reads_no_music():
    switch = load_meter.Listening()
    switch.set_quiet("08:00")
    assert switch.hold() is False and not switch.holds() and switch.holds(quiet=True)
    assert not switch.active and switch.wait_line() is None
    meter = load_meter.LoadMeter("lite", listening_switch=switch)
    assert not meter.playback_active


def test_the_hours_quiet_subscribers_hear_each_change_of_their_line_once():
    switch = load_meter.Listening()
    heard = []
    switch.subscribe_quiet(lambda on: heard.append((on, switch.wait_line(quiet=True))))
    switch.set_quiet("08:00")
    switch.set_quiet("08:00")
    switch.set_quiet("09:00")                           # moved while on: the line says the new end
    switch.set_quiet(None)
    assert heard == [(True, "Waits for the quiet hours to end at 08:00"),
                     (True, "Waits for the quiet hours to end at 09:00"), (False, None)]


def test_an_async_heavy_hold_waits_for_the_hours_and_a_closed_switch_lets_it_go():
    import asyncio
    switch = load_meter.Listening()
    switch.set_quiet("08:00")

    async def run():
        held = asyncio.ensure_future(switch.hold_async(quiet=True))
        music_only = await switch.hold_async()
        await asyncio.sleep(0.05)
        assert not held.done()
        threading.Thread(target=switch.set_quiet, args=(None,)).start()
        return music_only, await asyncio.wait_for(held, WAIT)
    assert asyncio.run(run()) == (False, True)


# ── the wait after the music (LISTEN-YIELD-2) ────────────────────────────────

def _stopped_music(switch, seconds, zone=None):
    """The wait after the music set to `seconds`, then a play and its stop:
    the wait's (monotonic) start."""
    switch.set_tail(seconds, zone)
    switch.set(True)
    switch.set(False)
    return time.monotonic()


def test_the_wait_after_the_music_holds_its_class_alone_and_says_until_when():
    switch = load_meter.Listening()
    switch.set_tail(1800)
    assert not switch.holds(quiet=True, tail=True)          # no stop heard since the start
    before = time.time()
    _stopped_music(switch, 1800, "Asia/Tokyo")
    lines = {f"Waits 30 min after HQPlayer stopped · resumes at "
             f"{datetime.fromtimestamp(at + 1800, ZoneInfo('Asia/Tokyo')).strftime('%H:%M')}"
             for at in (before, time.time())}
    assert switch.holds(quiet=True, tail=True) and switch.wait_line(quiet=True, tail=True) in lines
    # the music's holds and the hours' alone never wait for it; `active` stays the music's
    assert not switch.holds() and not switch.holds(quiet=True) and not switch.active
    assert switch.hold(quiet=True) is False and 1790 < switch.tail_left() <= 1800
    switch.set_quiet("08:00")                               # the hours say theirs first
    assert switch.wait_line(quiet=True, tail=True) == QUIET_LINE
    switch.set(True)                                        # a play ends the wait
    assert switch.wait_line(quiet=True, tail=True) == load_meter.LISTENING_WAIT
    assert switch.tail_left() is None


def test_a_held_pass_goes_on_at_the_waits_end_with_no_edge_to_wake_it():
    """The wait's end is a time: the hold's one timed wait on the switch's
    condition ends there, nothing setting the switch meanwhile."""
    switch = load_meter.Listening()
    began = _stopped_music(switch, 0.4)
    t, lines, waits = _held(switch, quiet=True, tail=True)
    t.join(WAIT)
    assert waits == [True] and len(lines) == 1 and lines[0].startswith("Waits 0 min after HQPlayer stopped")
    assert 0.4 <= time.monotonic() - began < 0.4 + 1.0
    assert not switch.holds(quiet=True, tail=True) and switch.tail_left() is None


def test_a_play_in_the_wait_is_the_musics_and_its_stop_begins_the_wait_again():
    switch = load_meter.Listening()
    _stopped_music(switch, 0.5)
    t, lines, waits = _held(switch, quiet=True, tail=True)
    assert _until(lambda: len(lines) == 1)
    switch.set(True)
    assert _until(lambda: lines[-1] == load_meter.LISTENING_WAIT)
    time.sleep(0.6)                                         # past the first wait's end: the music holds
    assert not waits
    stopped = time.monotonic()
    switch.set(False)
    t.join(WAIT)
    assert waits == [True] and time.monotonic() - stopped >= 0.5
    assert len(lines) == 3 and lines[2].startswith("Waits 0 min after HQPlayer stopped")


def test_a_change_of_the_wait_is_read_at_once_by_every_hold_and_heard_once():
    switch = load_meter.Listening()
    heard = []
    switch.subscribe_tail(lambda: heard.append(switch.tail_left()))
    _stopped_music(switch, 3600)
    assert len(heard) == 1 and heard[0] is None             # heard before the stop: no wait yet
    t, lines, waits = _held(switch, quiet=True, tail=True)
    assert _until(lambda: len(lines) == 1) and "60 min" in lines[0]
    switch.set_tail(3600)                                   # the same length: nothing to hear
    assert len(heard) == 1
    switch.set_tail(0)                                      # Off: at once
    t.join(WAIT)
    assert waits == [True] and len(heard) == 2 and heard[1] is None


# ── which passes wait for the hours ──────────────────────────────────────────

# Every reference to the switch's holds and its `active` in the tree, by file,
# function and name: "quiet" a hold of the heavy class (QUIET-PI-1 § 0.4,
# the design session's answer Q3), "tail" one of them that waits through the
# wait after the music too (the background's model passes and the similar
# artists' round — never a person's analysis run, LISTEN-YIELD-2), "music" one that waits for the music
# alone, or a reader of the music, "ref" the hold handed on as a callable
# (a music hold). What never waits — playback, the queue, the tracker and
# scrobbles, the Web UI, the assistant, a person's scan or backup, an artist
# page's ListenBrainz request, serving peers, chat, Support, the DHT's key
# re-announce — has no heavy hold here.
HOLD_SITES = {
    # The text half: the hours and the wait after the music (LISTEN-YIELD-2)
    ("backend/background_enrichment.py", "_forward_stop", "holds"): {"tail"},
    ("backend/background_enrichment.py", "_text_half_line", "holds"): {"tail"},
    # The loop's network steps: a night does not hold them (§ 0.4); its heavy
    # halves end at _heavy_seam in the hours, and their end wakes the loop
    ("backend/background_enrichment.py", "_seam", "hold"): {"music"},
    ("backend/artist_kin.py", "ArtistKin._ends", "holds"): {"tail"},
    ("backend/artist_kin.py", "ArtistKin._run", "hold"): {"tail"},
    ("backend/canon/ai_canon.py", "ai_canonize_stream._hold", "hold"): {"quiet"},
    ("backend/canon/scrobbles.py", "_consume", "hold"): {"music"},
    ("backend/commons.py", "start.run", "hold"): {"music"},
    ("backend/credits.py", "AlbumCredits._run", "hold"): {"music", "ref"},
    # The database's maintenance: before each index it rebuilds, table it ANALYZEs or VACUUMs
    ("backend/db_migrate.py", "_held", "hold"): {"quiet"},
    ("backend/dump_job.py", "DumpJob.run", "hold"): {"quiet"},
    ("backend/dump_job.py", "Music.__call__", "hold"): {"quiet"},
    ("backend/dump_job.py", "Music.due", "holds"): {"quiet"},
    ("backend/gear_research_worker.py", "_drain_queue", "hold"): {"quiet"},
    ("backend/lastfm_history.py", "_run", "hold"): {"music"},
    ("backend/listenbrainz_history.py", "_place_export", "hold"): {"music"},
    ("backend/listenbrainz_history.py", "_walk", "hold"): {"music"},
    ("backend/main.py", "_canon_trigger_worker", "hold"): {"quiet"},
    ("backend/main.py", "_scan_loop", "active"): {"music"},
    ("backend/main.py", "_start_slice_checker.run", "hold"): {"music"},
    ("backend/main.py", "_start_slice_rebuilder.run", "hold"): {"music"},
    ("backend/main.py", "_waits_for_music", "active"): {"music"},
    # A launcher's model stack (FIRST-RUN-1): each wheel's unpack, the ready
    # check and the attach wait for the music alone, never the hours (D8)
    ("backend/ml_stack.py", "_hold", "hold"): {"music"},
    ("backend/mb_answers.py", "_Worker._run", "active"): {"music"},
    ("backend/mb_answers.py", "_Worker._run", "hold"): {"music"},
    ("backend/notary.py", "_Notary._loop", "hold"): {"music"},
    ("backend/notary.py", "_Notary._sign", "hold"): {"music"},
    # The one place that says when the re-read of old tracks works (KEY-TEMPO-2)
    ("backend/reread.py", "Reread._rests", "hold"): {"tail"},
    ("backend/reread.py", "Reread._rests", "holds"): {"tail"},
    ("backend/routers/home.py", "_listens_written", "hold"): {"music"},
    ("backend/routers/p2p.py", "identity_proof_task", "hold"): {"ref"},
    # A stream's analysis: in the share, never held by the hours (Q2)
    ("backend/streaming/enrichment.py", "_StreamWorker._accelerator", "active"): {"music"},
    ("backend/streaming/enrichment.py", "_StreamWorker._turn", "hold"): {"music"},
    # ...and its forwards are cut for the music alone (B-417)
    ("backend/streaming/enrichment.py", "_music_plays", "active"): {"music"},
    # The music's wait inside the lane, the hours' outside it (device.step_out);
    # never the wait after the music: a person pressed Analyse, which is
    # "now" (LISTEN-YIELD-2)
    ("backend/track_enrichment.py", "run_parallel_enrichment._seam", "hold"): {"music", "quiet"},
    ("backend/track_enrichment.py", "run_parallel_enrichment._seam", "holds"): {"quiet"},
    ("backend/track_enrichment.py", "run_parallel_enrichment._turn", "hold"): {"quiet"},
    # Before each track of a pass's batch (B-295) and each module of a
    # forward (B-417): asks, never waits
    ("backend/track_enrichment.py", "run_parallel_enrichment._must_stop", "holds"): {"quiet"},
    ("desktop/p2p/dht_service.py", "_TraversalLane._run", "active"): {"music"},
    ("desktop/p2p/dht_service.py", "_TraversalLane._run", "hold_async"): {"music"},
    ("desktop/p2p/lb_slice_cycle.py", "LbSliceCycle.run", "hold_async"): {"music"},
    ("desktop/p2p/mb_slice_cycle.py", "MbSliceCycle.run", "hold_async"): {"music"},
    ("desktop/p2p/p2p_manager.py", "P2PManager._start_identity_proof_worker", "hold"): {"ref"},
    ("desktop/p2p/sync_walk.py", "SyncWalk._hold_for_music", "hold"): {"quiet"},
    ("desktop/p2p/sync_walk.py", "SyncWalk.hold_for_reads", "hold_async"): {"quiet"},
    ("desktop/p2p/sync_walk.py", "SyncWalk.run", "hold_async"): {"quiet"},
    ("desktop/sync_client.py", "SyncClient.__init__", "hold"): {"ref"},
}


def _switch_sites() -> dict:
    def is_switch(node) -> bool:
        return ((isinstance(node, ast.Name) and node.id == "listening")
                or (isinstance(node, ast.Attribute) and node.attr == "listening"))

    found = {}
    for path in sorted([*(REPO / "backend").rglob("*.py"), *(REPO / "desktop").rglob("*.py")]):
        rel = path.relative_to(REPO).as_posix()
        if "/tests/" in rel:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Attribute) and node.attr in ("hold", "hold_async", "holds", "active")
                    and is_switch(node.value)):
                continue
            names, up = [], parents.get(node)
            while up is not None:
                if isinstance(up, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    names.append(up.name)
                up = parents.get(up)
            call = parents.get(node)
            if node.attr == "active":
                kind = "music"
            elif isinstance(call, ast.Call) and call.func is node:
                def said(arg):
                    v = [k.value for k in call.keywords if k.arg == arg]
                    return bool(v) and isinstance(v[0], ast.Constant) and v[0].value is True
                # "tail": the hours and the wait after the music (LISTEN-YIELD-2)
                kind = ("tail" if said("tail") else "quiet") if said("quiet") else "music"
            else:
                kind = "ref"
            found.setdefault((rel, ".".join(reversed(names)) or "<module>", node.attr), set()).add(kind)
    return found


def test_every_hold_on_the_switch_is_classified_and_holds_as_its_class():
    found = _switch_sites()
    new = {k: v for k, v in found.items() if k not in HOLD_SITES}
    assert not new, f"a hold site this list does not classify — heavy (quiet=True) or the music's: {new}"
    gone = set(HOLD_SITES) - set(found)
    assert not gone, f"classified sites no longer in the tree: {gone}"
    wrong = {k: (found[k], HOLD_SITES[k]) for k in HOLD_SITES if found[k] != HOLD_SITES[k]}
    assert not wrong, f"sites that hold otherwise than their class (found, classified): {wrong}"


def test_a_new_heavy_loop_with_an_unclassified_hold_is_caught(tmp_path, monkeypatch):
    """The list fails a hold it does not name — a heavy loop added later
    cannot slip into the night unclassified."""
    tree = tmp_path / "tree"
    (tree / "backend").mkdir(parents=True)
    (tree / "desktop").mkdir()
    (tree / "backend" / "new_pass.py").write_text(textwrap.dedent("""
        from desktop.p2p import load_meter

        def a_heavy_loop():
            while True:
                load_meter.listening.hold()
    """))
    monkeypatch.setattr(sys.modules[__name__], "REPO", tree)
    assert _switch_sites() == {("backend/new_pass.py", "a_heavy_loop", "hold"): {"music"}}


# ── the background's share ───────────────────────────────────────────────────

_SHARE_SCRIPT = textwrap.dedent("""
    import json, os, subprocess, sys, threading
    import numpy                                      # its BLAS's threads made by the main thread
    import hardware_profile
    cores = len(os.sched_getaffinity(os.getpid()))
    profile = hardware_profile.HardwareProfile("lite", "auto", sys.argv[1], None, 4.0, 4.0, cores,
                                               models="on")
    out = {}

    def state():
        tid = threading.get_native_id()
        return sorted(os.sched_getaffinity(tid)), os.getpriority(os.PRIO_PROCESS, tid)

    def made():
        out["made"] = state()

    def background():
        out["applied"] = hardware_profile.into_the_share(profile)
        out["background"] = state()
        t = threading.Thread(target=made)
        t.start()
        t.join()
        child = subprocess.run([sys.executable, "-c", "import os; print(sorted(os.sched_getaffinity(0)), "
                                "os.getpriority(os.PRIO_PROCESS, 0))"], capture_output=True, text=True)
        out["child"] = child.stdout.strip()

    def person():
        out["person"] = state()

    t = threading.Thread(target=background)
    t.start()
    t.join()
    t = threading.Thread(target=person)
    t.start()
    t.join()
    out["main"] = state()
    from threadpoolctl import threadpool_info
    out["blas"] = [i["num_threads"] for i in threadpool_info() if i["prefix"] == "libscipy_openblas"]
    print(json.dumps(out))
""")


def _share_run(device: str) -> dict:
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(BACKEND), str(REPO)])}
    done = subprocess.run([sys.executable, "-c", _SHARE_SCRIPT, device], capture_output=True, text=True,
                          env=env, cwd=BACKEND, timeout=120)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


linux = pytest.mark.skipif(not hasattr(os, "sched_setaffinity"), reason="thread affinity is Linux's")


@linux
@pytest.mark.background_share
def test_a_background_thread_runs_on_half_the_cpus_at_nice_19_and_so_does_all_it_makes():
    from desktop import machine_tier
    cpus = sorted(os.sched_getaffinity(os.getpid()))
    if len(cpus) < 2:
        pytest.skip("one CPU: the share is all of it")
    share = cpus[-max(1, machine_tier.usable_cores() // 2):]
    out = _share_run("cpu")
    assert out["applied"] is True
    assert out["background"] == [share, 19]
    assert out["made"] == [share, 19]                               # an OpenMP team's worker
    assert out["child"] == f"{share} 19"                            # ffmpeg
    # A person's thread made after it: every CPU, normal priority
    assert out["person"] == [cpus, 0] and out["main"] == [cpus, 0]
    assert out["blas"] and set(out["blas"]) == {1}


@linux
@pytest.mark.background_share
def test_a_node_whose_models_have_an_accelerator_keeps_its_threads_as_they_are():
    out = _share_run("cuda")
    cpus = sorted(os.sched_getaffinity(os.getpid()))
    assert out["applied"] is False and out["background"] == [cpus, 0] and out["child"] == f"{cpus} 0"


def test_lite_s_torch_team_is_the_share_s_size():
    import hardware_profile
    for cores, team in ((1, 1), (2, 1), (3, 1), (4, 2), (8, 4)):
        p = hardware_profile.HardwareProfile("lite", "auto", "cpu", None, 4.0, 4.0, cores)
        assert p.torch_cpu_threads == team and p.quiet_by_default
    gpu = hardware_profile.HardwareProfile("full", "auto", "cuda", "x", 16.0, 32.0, 16)
    mac = hardware_profile.HardwareProfile("standard", "auto", "mps", "x", 16.0, 16.0, 10)
    off = hardware_profile.HardwareProfile("lite", "auto", "cpu", None, 4.0, 4.0, 4, models="off")
    assert not (gpu.quiet_by_default or mac.quiet_by_default or off.quiet_by_default)


# ── the settings ─────────────────────────────────────────────────────────────

@pytest.fixture
def routes(monkeypatch):
    s = pytest.importorskip("routers.settings")
    import hardware_profile
    store, woke, said = {}, [], []
    monkeypatch.setattr(s, "_write", store.__setitem__)
    monkeypatch.setattr(s, "_read", lambda k: store.get(k, s._DEFAULTS.get(k)))
    monkeypatch.setattr(s, "db_execute", said.append)
    monkeypatch.setattr(s, "_hours_zone_known", None)

    def write_if_none(sql, params):
        # _WRITE_IF_NONE as the store has it; the statement itself is
        # tested on a database (test_the_zone_is_written_only_where_none_is)
        assert sql is s._WRITE_IF_NONE
        key, value = params
        if store.get(key) is not None:
            return None
        store[key] = json.loads(value)
        return {"key": key}
    monkeypatch.setattr(s, "db_query_one", write_if_none)
    monkeypatch.setattr(s.nightly, "changed", lambda: woke.append("night"))
    monkeypatch.setattr(s.quiet_hours, "changed", lambda: woke.append("quiet"))
    monkeypatch.setattr(s, "_hardware_state", lambda: {"quiet": s._quiet_state()})
    monkeypatch.setattr(hardware_profile, "resolve", lambda: hardware_profile.HardwareProfile(
        "lite", "auto", "cpu", None, 4.0, 4.0, 4))
    return types.SimpleNamespace(s=s, store=store, woke=woke, said=said)


def test_a_cpu_node_keeps_the_hours_by_default_and_says_them_for_the_launcher(routes):
    s = routes.s
    assert s.quiet_on() and s.quiet_window().start == 23 and s.quiet_window().hours == 9
    s.quiet_changed()
    assert routes.store[load_meter.QUIET_SETTING] == {"start": 23, "hours": 9, "zone": None}
    assert routes.said == [f"NOTIFY {load_meter.QUIET_CHANNEL}"] and routes.woke == ["quiet", "night"]


def test_the_switch_is_saved_with_the_browsers_zone_once_and_the_hours_with_theirs(routes):
    s = routes.s
    state = s.put_quiet_hours(s.QuietPrefs(enabled=False, zone="Europe/Kyiv"))
    assert routes.store["quiet.enabled"] is False and "quiet.window_zone" not in routes.store
    assert state["quiet"]["on"] is False and routes.store[load_meter.QUIET_SETTING] is None
    s.put_quiet_hours(s.QuietPrefs(enabled=True, zone="Europe/Kyiv"))
    assert routes.store["quiet.window_zone"] == "Europe/Kyiv"
    s.put_quiet_hours(s.QuietPrefs(enabled=True, zone="America/New_York"))   # chosen once: kept
    assert routes.store["quiet.window_zone"] == "Europe/Kyiv"
    s.put_quiet_hours(s.QuietPrefs(start=22, hours=8, zone="Europe/Warsaw"))
    assert (routes.store["quiet.window_start"], routes.store["quiet.window_hours"],
            routes.store["quiet.window_zone"]) == (22, 8, "Europe/Warsaw")
    assert routes.store[load_meter.QUIET_SETTING] == {"start": 22, "hours": 8, "zone": "Europe/Warsaw"}
    assert routes.woke.count("quiet") == 4 and routes.woke.count("night") == 4
    with pytest.raises(Exception):
        s.put_quiet_hours(s.QuietPrefs(start=22))
    for bad in ({"start": 24, "hours": 4}, {"start": 3, "hours": 0}, {"start": 3, "hours": 24},
                {"start": 3, "hours": 4, "zone": "../etc"}):
        with pytest.raises(Exception):
            s.QuietPrefs(**bad)


def test_the_row_names_the_hours_ends_by_their_offset(routes, monkeypatch):
    s = routes.s
    routes.store.update({"quiet.window_zone": "Europe/Kyiv"})
    monkeypatch.setattr(s.time, "time", lambda: _utc(2026, 12, 1, 12))
    q = s._quiet_state()
    assert q["on"] and q["by_default"] and (q["start"], q["hours"], q["zone"]) == (23, 9, "Europe/Kyiv")
    assert (q["starts_at"], q["starts_utc_offset_min"]) == ("2026-12-01T21:00:00+00:00", 120)
    assert (q["ends_at"], q["ends_utc_offset_min"]) == ("2026-12-02T06:00:00+00:00", 120)


def test_the_first_page_says_the_persons_zone_once(routes):
    """A node keeping the hours by default knows no zone until a page says
    its own: the first one that connects; a later one changes nothing."""
    s = routes.s
    assert s.put_quiet_zone(s.QuietZone(zone="Europe/Kyiv")) == {"zone": "Europe/Kyiv"}
    assert routes.store["quiet.window_zone"] == "Europe/Kyiv" and routes.woke == ["quiet", "night"]
    assert s.put_quiet_zone(s.QuietZone(zone="America/New_York")) == {"zone": "Europe/Kyiv"}
    assert routes.woke == ["quiet", "night"]


def test_a_flag_left_false_by_a_slower_read_is_set_where_a_zone_is_found(routes, monkeypatch):
    s = routes.s
    routes.store["quiet.window_zone"] = "Europe/Kyiv"
    monkeypatch.setattr(s, "_hours_zone_known", False)
    assert s.put_quiet_zone(s.QuietZone(zone="UTC")) == {"zone": "Europe/Kyiv"}
    assert s._hours_zone_known is True and routes.woke == []


def test_the_zone_is_written_only_where_none_is(scratch_dsn):
    """The one statement: no row, or a JSON null, takes the zone; a zone a
    page set the hours with (or another first page) keeps it."""
    import psycopg2
    s = pytest.importorskip("routers.settings")
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    try:
        def put(zone):
            with conn.cursor() as cur:
                cur.execute(s._WRITE_IF_NONE, ("quiet.window_zone", json.dumps(zone)))
                return cur.fetchone()

        def stored():
            with conn.cursor() as cur:
                cur.execute("SELECT value FROM user_settings WHERE key = 'quiet.window_zone'")
                return cur.fetchone()[0]
        assert put("Europe/Kyiv") == ("quiet.window_zone",) and stored() == "Europe/Kyiv"
        assert put("UTC") is None and stored() == "Europe/Kyiv"
        with conn.cursor() as cur:
            cur.execute("UPDATE user_settings SET value = 'null'::jsonb WHERE key = 'quiet.window_zone'")
        assert put("UTC") == ("quiet.window_zone",) and stored() == "UTC"
    finally:
        conn.close()


def test_the_connection_asks_for_the_zone_while_the_node_knows_none(routes, monkeypatch):
    """Known as the hours were last resolved — at the start, at every change
    —, never read from the database on a connection's way in."""
    import asyncio
    s = routes.s
    monkeypatch.setattr(s, "_hours_zone_known", None)
    monkeypatch.setattr(s, "_guidance_word", lambda stream: None)
    monkeypatch.setattr(s._guidance, "said", {"seq": 1})
    monkeypatch.setattr(s, "phantom_places", lambda: {})
    monkeypatch.setattr(s, "terms_state", lambda: {})
    stream = types.SimpleNamespace(id="ab12")
    words = lambda: asyncio.run(s.library_connect_words(stream))[1]
    assert words() == ("stream", {"id": "ab12", "asks_zone": False})      # not resolved yet
    s.quiet_changed()
    assert words() == ("stream", {"id": "ab12", "asks_zone": True})
    s.put_quiet_zone(s.QuietZone(zone="Europe/Kyiv"))
    assert words() == ("stream", {"id": "ab12", "asks_zone": False})


def test_hours_merged_from_a_backup_are_resolved_again(routes):
    s = routes.s
    s._on_sync_notify([types.SimpleNamespace(channel=load_meter.HOURS_CHANNEL, payload="")])
    assert routes.said == [f"NOTIFY {load_meter.QUIET_CHANNEL}"] and routes.woke == ["quiet", "night"]


def test_the_hours_are_the_machines_switch_and_the_persons_hours():
    """Whether the hours are kept is the machine's (a bedroom Pi, an office
    desktop); the hours themselves are the person's, and travel."""
    import life_merge
    from desktop import node_backup as nb
    assert {"quiet.enabled", "quiet.kept"} <= nb.MACHINE_SETTINGS
    hours = {"quiet.window_start", "quiet.window_hours", "quiet.window_zone"}
    assert hours <= nb.PERSON_SETTINGS and hours <= life_merge.SETTINGS_ALLOWLIST


def test_a_launchers_process_keeps_the_hours_its_backend_said(scratch_dsn):
    import psycopg2
    from desktop.p2p.p2p_manager import P2PManager
    me = types.SimpleNamespace(db_dsn=scratch_dsn)
    assert P2PManager._kept_quiet_hours(me) is None                     # nothing said yet
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO user_settings (key, value) VALUES (%s, %s::jsonb)",
                        (load_meter.QUIET_SETTING, json.dumps({"start": 22, "hours": 8, "zone": "UTC"})))
        w = P2PManager._kept_quiet_hours(me)
        assert (w.start, w.hours, w.zone) == (22, 8, "UTC")
        with conn.cursor() as cur:
            cur.execute("UPDATE user_settings SET value = 'null'::jsonb WHERE key = %s",
                        (load_meter.QUIET_SETTING,))
        assert P2PManager._kept_quiet_hours(me) is None                 # off
    finally:
        conn.close()


# ── the waits said where they are shown (B-296) ──────────────────────────────

def test_the_gear_drain_says_why_it_waits_and_wakes_the_gear_pages_at_each_change(monkeypatch):
    """The drain's hold before its next claim says its line (the hours',
    the music's when it comes) as `held()`, and every change — its start,
    its reason, its end — wakes the gear pages' `research` word, as a row's
    transition does. Nothing is read on a timer."""
    import gear_research_worker as gear
    from routers import gear_models
    woke = []
    monkeypatch.setattr(gear_models, "wake_research_pages", lambda: woke.append(gear.held()))
    monkeypatch.setattr(gear, "_worker_running", True)
    monkeypatch.setattr(gear, "nobody_researches", lambda: False)
    monkeypatch.setattr(gear, "waits_for_claude", lambda look=True: False)
    monkeypatch.setattr(gear, "_claim_next", lambda: None)
    monkeypatch.setattr(gear, "_claim_next_pair", lambda: None)
    switch = load_meter.listening
    switch.set_quiet("08:00")
    drain = threading.Thread(target=gear._drain_queue, daemon=True)
    drain.start()
    assert _until(lambda: len(woke) == 1)
    assert gear.held() == {"for": "quiet", "line": QUIET_LINE}
    switch.set(True)
    assert _until(lambda: len(woke) == 2)
    assert gear.held() == {"for": "music", "line": load_meter.LISTENING_WAIT}
    switch.set(False)
    assert _until(lambda: len(woke) == 3)
    switch.set_quiet(None)
    drain.join(WAIT)
    assert not drain.is_alive() and gear.held() is None
    assert woke == [{"for": "quiet", "line": QUIET_LINE},
                    {"for": "music", "line": load_meter.LISTENING_WAIT},
                    {"for": "quiet", "line": QUIET_LINE}, None]


def test_a_queued_model_carries_the_drains_wait_and_no_other_row_does(scratch_dsn, monkeypatch):
    """The gear list and the sheet read the wait on a model still queued;
    one researched, being researched or failed says its own state."""
    import uuid
    import db_pool
    import psycopg2
    import psycopg2.pool
    import gear_research_worker as gear
    from routers import gear_models, profile
    pool = psycopg2.pool.ThreadedConnectionPool(1, 2, dsn=scratch_dsn)
    monkeypatch.setattr(db_pool, "_pool", pool)
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    models = {}
    try:
        with conn.cursor() as cur:
            brand = str(uuid.uuid4())
            cur.execute("INSERT INTO gear_brands (id, name) VALUES (%s, 'Meze')", (brand,))
            for state in ("queued", "researching", "cached", "failed"):
                models[state] = str(uuid.uuid4())
                cur.execute("""INSERT INTO gear_models (id, brand_id, model, category, research_state)
                               VALUES (%s, %s, %s, 'headphones', %s::gear_research_state)""",
                            (models[state], brand, f"ARTA {state}", state))
                cur.execute("INSERT INTO user_gear (gear_model_id) VALUES (%s)", (models[state],))
        waits = {"for": "quiet", "line": QUIET_LINE}
        monkeypatch.setattr(gear, "nobody_researches", lambda: False)
        monkeypatch.setattr(gear, "_held", waits)
        listed = {r["gear_model_id"]: r["research_waits"] for r in profile._load_gear_rows()}
        assert listed == {models["queued"]: waits, models["researching"]: None,
                          models["cached"]: None, models["failed"]: None}
        assert gear_models.get_gear_model(models["queued"])["research_waits"] == waits
        assert gear_models.get_gear_model(models["cached"])["research_waits"] is None
        monkeypatch.setattr(gear, "_held", None)
        assert gear_models.get_gear_model(models["queued"])["research_waits"] is None
    finally:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM gear_models")
            cur.execute("DELETE FROM gear_brands")
        conn.close()
        pool.closeall()


def test_the_canon_triggers_wait_is_said_in_the_log(monkeypatch, caplog):
    """No page shows the trigger: the log says why it waits, at the wait's
    start and at each change of its reason."""
    import logging
    monkeypatch.chdir(BACKEND)
    import main
    runs = []
    monkeypatch.setattr(main, "_canon_run", lambda full, owned, phantom, residue: runs.append(owned))
    wanted = {k: (set(v) if isinstance(v, set) else v) for k, v in main._canon_wanted.items()}
    switch = load_meter.listening
    switch.set_quiet("08:00")
    try:
        with caplog.at_level(logging.INFO, logger=main.logger.name):
            main._start_canon_trigger(owned=["artist-a"])
            assert _until(lambda: "Canonicalize trigger: " + QUIET_LINE in caplog.text)
            switch.set(True)
            assert _until(lambda: "Canonicalize trigger: " + load_meter.LISTENING_WAIT in caplog.text)
            switch.set(False)
            switch.set_quiet(None)
            assert _until(lambda: runs and not main._canon_trigger_running)
        assert runs == [["artist-a"]]
    finally:
        main._canon_wanted.clear()
        main._canon_wanted.update(wanted)


_SHELL = (BACKEND / "static" / "app-shell.js").read_text(encoding="utf-8")


def _js(head: str, end: str = "\n  }\n") -> str:
    start = _SHELL.index(f"\n  {head}") + 1
    return _SHELL[start:_SHELL.index(end, start) + len(end)]


_WAITS_DRIVER = r"""
'use strict';
let _aiCanonShown = [];
const canonRowHtml = () => '';
const canonPicksHtml = () => '';
const escapeProfileHtml = s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;');
const notices = { get: () => null };
const CATEGORY_SIGNATURE_SPEC = {}, humanizeSpecValue = v => v;
%(fns)s
const text = html => html.replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' ').trim();
const ai = job => ({ canonization: { available: true, enabled: true, free: true, mb_dump: true,
                                      job: { running: true, total: 9, processed: 3, ...job } } });
const held = html => (html.match(/<div class="action-progress" data-canon-held>(.*?)<\/div>/) || [])[1] || null;
console.log(JSON.stringify({
  canonHeld: held(_renderAiCanon(ai({ held: 'Waits for the quiet hours to end at 08:00' }), true)),
  canonGoes: held(_renderAiCanon(ai({ held: null }), true)),
  chipQuiet: text(researchChipHTML({ research_state: 'queued', research_waits: { for: 'quiet', line: 'x' } })),
  chipMusic: text(researchChipHTML({ research_state: 'queued', research_waits: { for: 'music', line: 'x' } })),
  chipNobody: text(researchChipHTML({ research_state: 'queued', research_waits: { for: 'claude', line: 'x' } })),
  chipQueued: text(researchChipHTML({ research_state: 'queued', research_waits: null })),
}));
"""


@pytest.mark.skipif(__import__("shutil").which("node") is None, reason="node not installed")
def test_the_strip_and_the_gear_chip_say_the_wait_while_it_lasts():
    """The AI canonization's strip says the hold's line under its bar while
    the run waits; a queued model's chip says what it waits for in its room,
    "Awaiting research" again once the drain goes on."""
    fns = "\n".join([_js("function _renderAiCanon(ai, offered) {"), _js("function researchChipHTML(gear) {"),
                     _js("const RESEARCH_WAITS = ", "};\n")])
    out = subprocess.run(["node", "-e", _WAITS_DRIVER % {"fns": fns}], capture_output=True, text=True,
                         timeout=30)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == {
        "canonHeld": "Waits for the quiet hours to end at 08:00", "canonGoes": None,
        "chipQuiet": "Waits out the quiet hours", "chipMusic": "Waits while HQPlayer plays",
        "chipNobody": "Waits for Claude", "chipQueued": "Awaiting research",
    }


def test_the_wait_after_the_music_is_the_profiles_until_the_person_sets_it(routes, monkeypatch):
    """30 min where the CPU runs the models, none with an accelerator, until
    the person picks one of the four; the pick reaches the switch at once,
    and travels with the person's backup."""
    import hardware_profile
    import life_merge
    from desktop import node_backup as nb
    s = routes.s
    switch = load_meter.listening
    assert s.after_music_min() == hardware_profile.AFTER_MUSIC_MIN == 30
    monkeypatch.setattr(hardware_profile, "resolve", lambda: hardware_profile.HardwareProfile(
        "full", "auto", "cuda", "a card", 24.0, 64.0, 16))
    assert s.after_music_min() == 0
    s.quiet_changed()                       # the backend's start resolves it with the hours
    switch.set(True)
    switch.set(False)
    assert switch.tail_left() is None
    monkeypatch.setattr(s, "_sync_state", lambda: {})
    s.put_sync_prefs(s.SyncPrefs(after_music_min=10))
    assert routes.store["enrichment.after_music_min"] == 10 and s.after_music_min() == 10
    assert 590 < switch.tail_left() <= 600 and switch.holds(quiet=True, tail=True)
    s.put_sync_prefs(s.SyncPrefs(after_music_min=0))
    assert routes.store["enrichment.after_music_min"] == 0 and switch.tail_left() is None
    for bad in (5, 15, -1, 120):
        with pytest.raises(Exception):
            s.SyncPrefs(after_music_min=bad)
    assert "enrichment.after_music_min" in nb.PERSON_SETTINGS & life_merge.SETTINGS_ALLOWLIST
