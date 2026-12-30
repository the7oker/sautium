"""A dump updates by night, in the window the person sets, and waits for the
music (DUMP-NIGHT-1, B-205).

- The window (dump_job.Window): a start hour and a length in the person's
  time zone — across a day's turn and the clocks' changes.
- The nightly check (dump_job.NightlyCheck): a start inside the window checks
  at once, one outside it starts nothing; what it queues begins only inside
  the window, and the window's end lets go of a job still waiting to begin.
- The load gives way to the music at its item boundaries — a download's
  chunk (the connection closed, resumed by Range, no attempt spent), a
  staging batch, a table with its indexes — never inside a transaction, and
  its row says so; the fake HQPlayer here is a PlaybackManager told
  "playing", as its status thread tells it.
- The window's settings are the person's (RESTORE-FIT-1's classes)."""

import contextlib
import hashlib
import http.server
import io
import json
import os
import sys
import tarfile
import threading
import time
import types
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import dump_job  # noqa: E402
from config import settings  # noqa: E402
from desktop import dump_sizes  # noqa: E402
from desktop.p2p import load_meter  # noqa: E402

WAIT = 5.0
KYIV = "Europe/Kyiv"


def _utc(*a) -> float:
    return datetime(*a, tzinfo=timezone.utc).timestamp()


def _until(pred, timeout=WAIT) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return False


# ── the window ───────────────────────────────────────────────────────────────

def test_the_next_check_is_tonights_start_before_the_window_and_tomorrows_after_it():
    w = dump_job.Window(3, 4, KYIV)                      # Kyiv is UTC+2 in December
    assert w.around(_utc(2026, 12, 1, 12)) == (_utc(2026, 12, 2, 1), _utc(2026, 12, 2, 5))
    assert w.around(_utc(2026, 12, 2, 3)) == (_utc(2026, 12, 2, 1), _utc(2026, 12, 2, 5))   # inside
    assert w.around(_utc(2026, 12, 2, 5)) == (_utc(2026, 12, 3, 1), _utc(2026, 12, 3, 5))   # its end
    assert w.around(_utc(2026, 12, 2, 0, 59)) == (_utc(2026, 12, 2, 1), _utc(2026, 12, 2, 5))


def test_a_window_across_midnight_is_the_one_begun_yesterday():
    w = dump_job.Window(23, 4, KYIV)
    # 01:00 Kyiv on the 2nd is inside the window opened at 23:00 on the 1st
    assert w.around(_utc(2026, 12, 1, 23)) == (_utc(2026, 12, 1, 21), _utc(2026, 12, 2, 1))
    # 03:30 Kyiv: past it, the next opens at 23:00 that day
    assert w.around(_utc(2026, 12, 2, 1, 30)) == (_utc(2026, 12, 2, 21), _utc(2026, 12, 3, 1))


def test_a_start_the_clocks_skip_is_the_moment_they_skip_to():
    """Kyiv springs forward on 2027-03-28 at 03:00 EET, to 04:00 EEST: that
    night's 03:00 does not exist, and the window opens at the change."""
    w = dump_job.Window(3, 4, KYIV)
    assert w.around(_utc(2027, 3, 27, 12)) == (_utc(2027, 3, 28, 1), _utc(2027, 3, 28, 5))
    # The night after, 03:00 is EEST: an hour earlier in UTC
    assert w.around(_utc(2027, 3, 28, 12)) == (_utc(2027, 3, 29, 0), _utc(2027, 3, 29, 4))


def test_a_start_the_clocks_repeat_is_its_first_time_and_the_length_is_elapsed():
    """Kyiv falls back on 2026-10-25 at 04:00 EEST, to 03:00 EET: 03:00
    comes twice, and the window opens at the first; it lasts four hours."""
    w = dump_job.Window(3, 4, KYIV)
    assert w.around(_utc(2026, 10, 24, 12)) == (_utc(2026, 10, 25, 0), _utc(2026, 10, 25, 4))
    assert w.around(_utc(2026, 10, 25, 12)) == (_utc(2026, 10, 26, 1), _utc(2026, 10, 26, 5))


def test_the_next_opening_and_the_zones_offset_from_utc_then():
    w = dump_job.Window(3, 4, KYIV)
    assert w.next_start(_utc(2026, 12, 1, 12)) == _utc(2026, 12, 2, 1)
    # Inside a window, or at its very start: the next night's
    assert w.next_start(_utc(2026, 12, 2, 3)) == _utc(2026, 12, 3, 1)
    assert w.next_start(_utc(2026, 12, 2, 1)) == _utc(2026, 12, 3, 1)
    assert w.utc_offset_min(_utc(2026, 12, 2, 1)) == 120
    assert dump_job.Window(3, 4, "America/St_Johns").utc_offset_min(_utc(2026, 12, 2, 1)) == -210


def test_the_offset_is_the_one_at_the_opening_across_the_clocks_change():
    """The day before Kyiv springs forward (2027-03-28) its offset is +02:00;
    the window's next opening is after the change, at +03:00."""
    w = dump_job.Window(3, 4, KYIV)
    now = _utc(2027, 3, 27, 12)
    opens = w.next_start(now)
    assert opens == _utc(2027, 3, 28, 1)
    assert (w.utc_offset_min(now), w.utc_offset_min(opens)) == (120, 180)


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="the machine's zone is set by TZ on Unix")
def test_no_zone_is_the_machines_own_local_time(monkeypatch):
    monkeypatch.setenv("TZ", "JST-9")   # UTC+9, no DST; a POSIX rule needs no zone files (an image may have none)
    time.tzset()
    try:
        w = dump_job.Window(3, 4, None)
        assert w.around(_utc(2026, 12, 1, 12)) == (_utc(2026, 12, 1, 18), _utc(2026, 12, 1, 22))
        assert w.utc_offset_min(_utc(2026, 12, 1, 18)) == 540
        # A zone this machine has no database for reads as its own time
        assert dump_job.Window(3, 4, "Nowhere/Atlantis").around(_utc(2026, 12, 1, 12)) == \
            w.around(_utc(2026, 12, 1, 12))
    finally:
        monkeypatch.undo()
        time.tzset()


# ── the nightly check ────────────────────────────────────────────────────────

class _Job:
    """A family as the nightly check sees it: its switch and its check."""

    def __init__(self, family, on=True):
        self.family, self.on, self.checks = family, on, []

    def auto_update(self):
        return self.on

    def nightly_check(self, until):
        self.checks.append(until)
        return False

    def _notify(self):
        pass


def _settings(start, hours, zone="UTC"):
    values = {dump_job.WINDOW_START: start, dump_job.WINDOW_HOURS: hours, dump_job.WINDOW_ZONE: zone}
    return values.get


@pytest.fixture
def nightly():
    made = []

    def make(jobs, read, retry_s=None):
        n = dump_job.NightlyCheck(jobs, read)
        if retry_s is not None:
            n.RETRY_S = retry_s
        made.append(n)
        n.start()
        return n
    yield make
    for n in made:
        n.stop()


def test_a_start_inside_the_window_checks_every_family_on_at_once(nightly):
    hour = datetime.now(timezone.utc).hour
    mb, lb, off = _Job("musicbrainz"), _Job("listenbrainz"), _Job("other", on=False)
    n = nightly((mb, lb, off), _settings((hour - 1) % 24, 3))
    assert _until(lambda: mb.checks and lb.checks)
    start, end = dump_job.Window((hour - 1) % 24, 3, "UTC").around(time.time())
    assert mb.checks == [end] and lb.checks == [end] and off.checks == []
    # The next check is the next night's, not this one's again
    assert _until(lambda: n.next_at == start + 86400)


def test_a_start_outside_the_window_starts_nothing_and_says_when_it_will(nightly):
    hour = datetime.now(timezone.utc).hour
    mb = _Job("musicbrainz")
    n = nightly((mb,), _settings((hour + 2) % 24, 1))
    start, _ = dump_job.Window((hour + 2) % 24, 1, "UTC").around(time.time())
    assert _until(lambda: n.next_at == start)
    assert mb.checks == []


def test_a_family_turned_on_inside_a_checked_window_is_checked_then_and_no_other_again(nightly):
    hour = datetime.now(timezone.utc).hour
    mb, lb = _Job("musicbrainz"), _Job("listenbrainz", on=False)
    n = nightly((mb, lb), _settings((hour - 1) % 24, 3))
    assert _until(lambda: mb.checks)
    lb.on = True
    n.changed()
    assert _until(lambda: lb.checks)
    time.sleep(0.1)
    assert len(mb.checks) == 1 and len(lb.checks) == 1


def test_nothing_on_is_no_next_check_until_a_family_is_turned_on(nightly):
    hour = datetime.now(timezone.utc).hour
    mb = _Job("musicbrainz", on=False)
    n = nightly((mb,), _settings((hour + 2) % 24, 1))
    time.sleep(0.1)
    assert n.next_at is None
    mb.on = True
    n.changed()
    start, _ = dump_job.Window((hour + 2) % 24, 1, "UTC").around(time.time())
    assert _until(lambda: n.next_at == start)
    mb.on = False
    n.changed()
    assert _until(lambda: n.next_at is None) and mb.checks == []


def test_a_pass_the_database_failed_is_tried_again_and_the_thread_lives(nightly, caplog):
    """PostgreSQL restarting at 03:00: the pass is logged and tried again."""
    hour = datetime.now(timezone.utc).hour
    values = _settings((hour - 1) % 24, 3)
    fails = [True]

    def read(key):
        if fails and fails.pop():
            raise RuntimeError("the database is restarting")
        return values(key)

    mb = _Job("musicbrainz")
    with caplog.at_level("ERROR", logger="dump_job"):
        nightly((mb,), read, retry_s=0.05)
        assert _until(lambda: mb.checks)
    assert any("nightly check failed" in r.message for r in caplog.records)


def test_the_deadline_it_handed_out_is_kept_when_the_window_moves(monkeypatch):
    """A job queued at 03:10 and held by the music: the person moves the
    window to the evening at 03:20 — the job still leaves at 07:00."""
    loader = _Loader("_night_loader_moved", latest="v2", loaded="v1")
    job, store = _job(monkeypatch, loader)
    store["test.auto_update"] = True
    end = time.time() + 2.0
    windows = [(end - 3600, end)]

    class _Moving(dump_job.Window):
        def around(self, now):
            s, e = windows[-1]
            return (s, e) if now < e else (s + 86400, e + 86400)

    load_meter.listening.set(True)
    n = dump_job.NightlyCheck((job,), lambda k: None)
    monkeypatch.setattr(n, "window", lambda: _Moving(3, 1, "UTC"))
    n.start()
    try:
        assert _until(lambda: job.state["waiting"])
        windows.append((end + 3600, end + 7200))        # moved past now: outside
        n.changed()
        assert _until(lambda: not job.state["running"])
        assert loader.loads == [] and store["test.last_check"]["outcome"] == "deferred"
    finally:
        n.stop()


class _Loader(types.ModuleType):
    """A loader as the job sees it, the mirror a stand-in: ``latest`` its
    newest version, ``loaded`` this node's."""

    SIZES = dump_sizes.MUSICBRAINZ

    def __init__(self, name, latest, loaded):
        super().__init__(name)
        self.latest, self.loaded, self.loads = latest, loaded, []

    def disk_budget(self, *ahead):
        return {"can_fit": True, "required_gb": 1, "free_gb": 10}

    def to_write(self):
        return 0, 0

    def cut_short(self):
        return False

    to_mend = cut_short

    def cut_on_disk(self):
        return None

    def latest_version(self):
        return self.latest

    def loaded_version(self):
        return self.loaded

    def refused(self, bad, version):
        return bad["version"] >= version

    def stats(self):
        return {"loaded": self.loaded is not None}

    def download_and_load(self, progress, force, hold):
        self.loads.append(time.time())
        return {"version": self.latest}


def _job(monkeypatch, loader):
    monkeypatch.setitem(sys.modules, loader.__name__, loader)
    store = {}
    job = dump_job.DumpJob("test", loader.__name__, "test", read=store.get,
                           write=store.__setitem__, notify=lambda: None)
    return job, store


def test_a_newer_dump_found_in_the_window_begins_in_it(monkeypatch):
    loader = _Loader("_night_loader_newer", latest="v2", loaded="v1")
    job, store = _job(monkeypatch, loader)
    job.nightly_check(until=time.time() + 60)
    assert _until(lambda: loader.loads and not job.state["running"])
    assert store["test.last_check"]["outcome"] == "newer"
    assert store["test.last_update_at"]


def test_a_download_asked_for_while_it_runs_is_the_one_that_runs(monkeypatch):
    """B-609 b: the node answered 409, so the launcher's window said the
    download "did not start" and the page drew its button again. Asked before
    the disk is: what the running one wrote is no shortage of room."""
    from fastapi import HTTPException
    from routers import settings as settings_router
    loader = _Loader("_night_loader_twice", latest="v2", loaded="v1")
    job, _store = _job(monkeypatch, loader)
    woke, room = [], {"can_fit": True, "required_gb": 20.0, "free_gb": 3.0}
    monkeypatch.setattr(settings_router, "notify_library_subscribers", lambda: woke.append(1))
    monkeypatch.setattr(loader, "disk_budget", lambda: room, raising=False)
    going, over = threading.Event(), threading.Event()

    def load(progress, force=False, hold=None):
        going.set()
        assert over.wait(WAIT)
        return {}
    monkeypatch.setattr(loader, "download_and_load", load, raising=False)
    assert settings_router._dump_update(job, False) == {"success": True, "running": False}
    assert going.wait(WAIT) and woke == []
    room["can_fit"] = False
    said = dict(job.state)
    assert settings_router._dump_update(job, False) == {"success": True, "running": True}
    assert woke == [1] and job.state == said                    # the page draws it anew, as it runs
    over.set()
    assert _until(lambda: not job.state["running"])
    with pytest.raises(HTTPException) as full:
        settings_router._dump_update(job, False)
    assert full.value.status_code == 507


def test_the_nights_job_a_person_asks_for_too_begins_past_the_windows_end(monkeypatch):
    """Waiting for the music as the window ends, it left unbegun: the person
    who pressed Download was told that it runs."""
    from routers import settings as settings_router
    loader = _Loader("_night_loader_asked", latest="v2", loaded="v1")
    job, _store = _job(monkeypatch, loader)
    monkeypatch.setattr(settings_router, "notify_library_subscribers", lambda: None)
    load_meter.listening.set(True)
    try:
        end = time.time() + 0.5
        assert job.nightly_check(until=end)
        assert _until(lambda: job.state["waiting"])
        assert settings_router._dump_update(job, False) == {"success": True, "running": True}
        assert _until(lambda: time.time() > end)
        load_meter.listening.interrupt()            # the nightly check's word at the window's end
        assert not _until(lambda: not job.state["running"], 0.3)
    finally:
        load_meter.listening.set(False)
    assert _until(lambda: loader.loads and not job.state["running"])


@pytest.mark.parametrize("asks", ["a person", "the night"])
@pytest.mark.parametrize("comes", ["as it mends", "as it is to end", "as it has ended"])
def test_a_download_asked_for_beside_the_starts_job_is_made_once(monkeypatch, asks, comes):
    """The start's job only puts right what a cut load left. A request found it running, was told so, and the job
    ended with nothing downloaded."""
    loader = _Loader("_night_loader_mends", latest="v2", loaded="v1")
    job, store = _job(monkeypatch, loader)
    left, begun, over, asked = [True], threading.Event(), threading.Event(), []

    def ask():
        if not asked:
            asked.append(True)
            job.start() if asks == "a person" else asked.append(job.nightly_check(until=time.time() + 60))

    def mend(progress):
        begun.set()
        assert over.wait(WAIT)
        left.clear()
    monkeypatch.setattr(loader, "cut_short", lambda: bool(left), raising=False)
    monkeypatch.setattr(loader, "to_mend", lambda: bool(left), raising=False)
    monkeypatch.setattr(loader, "mend", mend, raising=False)

    class Lock:
        """The job's own: a request comes between all it has read and the lock it decides under."""
        real = job.lock

        def __enter__(self):
            if comes == "as it is to end" and over.is_set():
                ask()
            return self.real.__enter__()

        def __exit__(self, *raised):
            return self.real.__exit__(*raised)
    job.lock = Lock()
    if comes == "as it has ended":
        job._notify = lambda: begun.is_set() and not job.state["running"] and ask()
    job.finish_cut()
    assert begun.wait(WAIT) and not job.state["finishes_cut"]
    if comes == "as it mends":
        ask()
    over.set()
    assert _until(lambda: loader.loads and not job.state["running"] and not dump_job._line)
    assert len(loader.loads) == 1 and job.state["error"] is None
    assert asks == "a person" or asked[1] and store["test.last_check"]["outcome"] == "newer"


@pytest.mark.parametrize("fails", ["the mending", "the room"])
def test_after_a_starts_job_that_failed_a_download_is_queued(monkeypatch, fails):
    """It is over: a request that finds its mark still on the job would take over nothing, and nothing would run."""
    loader = _Loader("_night_loader_failed", latest="v2", loaded="v1")
    job, _store = _job(monkeypatch, loader)
    for name in ("cut_short", "to_mend"):
        monkeypatch.setattr(loader, name, lambda: True, raising=False)
    with monkeypatch.context() as m:
        m.setattr(loader, "cut_on_disk", lambda: {"version": "v2"})
        m.setattr(loader, "mend", lambda progress: 1 / 0 if fails == "the mending" else None, raising=False)
        m.setattr(loader, "disk_budget", lambda *ahead: {"can_fit": False, "required_gb": 2, "free_gb": 1})
        job.finish_cut()
        assert _until(lambda: not job.state["running"] and not dump_job._line)
    assert job.state["error"] and not loader.loads
    monkeypatch.setattr(loader, "mend", lambda progress: None, raising=False)
    job.start()
    assert _until(lambda: loader.loads and not job.state["running"] and not dump_job._line)
    assert len(loader.loads) == 1 and job.state["error"] is None


def _next_start(job, store):
    """The node starts anew over the settings as they stood."""
    after = dump_job.DumpJob("test", job._loader_name, "test", read=store.get, write=store.__setitem__,
                             notify=lambda: None)
    after.finish_cut()
    return after


@pytest.mark.parametrize("asks", ["a new job", "the night's", "the start's"])
def test_a_download_asked_for_and_not_begun_is_asked_for_again_by_the_next_start(monkeypatch, asks):
    """The wizard's: the wish was over once the job was queued, and it waits there for the music, for hours; the
    computer switched off meanwhile, nobody ever downloaded anything."""
    loader = _Loader("_night_loader_wished", latest="v2", loaded=None)
    job, store = _job(monkeypatch, loader)
    going, seen = threading.Event(), {}
    # An archive that is whole on the disk is read again and loaded
    phases = ("verifying", "loading") if asks == "the start's" else ("verifying", "downloading", "loading")

    def load(progress, force=False, hold=None):
        for phase in phases:
            progress({"phase": phase})
            seen.setdefault(phase, dict(store))
        loader.loads.append(1)
        return {}
    monkeypatch.setattr(loader, "download_and_load", load, raising=False)
    if asks == "the start's":
        for name in ("cut_short", "to_mend"):
            monkeypatch.setattr(loader, name, lambda: True, raising=False)
        monkeypatch.setattr(loader, "mend", lambda progress: going.wait(WAIT), raising=False)
    load_meter.listening.set(True)
    try:
        if asks == "the night's":
            assert job.nightly_check(until=time.time() + 60)
        elif asks == "the start's":
            job.finish_cut()
        assert not store.get("test.dump_wished")                    # a person's alone
        if asks == "the night's":
            with pytest.raises(dump_job.DumpBusy):
                job.start()
        else:
            job.start()
        going.set()
        assert _until(lambda: job.state["waiting"])
        cut = dict(store)
    finally:
        load_meter.listening.set(False)
    assert _until(lambda: loader.loads and not job.state["running"] and not dump_job._line)

    for name in ("cut_short", "to_mend"):
        monkeypatch.setattr(loader, name, lambda: False, raising=False)
    begun = {phase: dict(said) for phase, said in seen.items()}
    after = _next_start(job, cut)
    assert _until(lambda: len(loader.loads) == 2 and not after.state["running"] and not dump_job._line)
    # Once it had begun, and once it is done, a start downloads nothing by itself
    assert begun["verifying"]["test.dump_wished"]
    for left in (*(begun[phase] for phase in phases[1:]), store, cut):
        assert not left["test.dump_wished"] and not _next_start(job, left).state["running"]
    assert len(loader.loads) == 2


def test_a_wish_the_next_start_has_no_room_for_is_refused_in_the_row_once(monkeypatch):
    loader = _Loader("_night_loader_wish_room", latest="v2", loaded=None)
    job, store = _job(monkeypatch, loader)
    store["test.dump_wished"] = True
    with monkeypatch.context() as m:
        m.setattr(loader, "disk_budget", lambda *ahead: {"can_fit": False, "required_gb": 42, "free_gb": 3})
        refused = _next_start(job, store)
        assert refused.state["error"] == (
            "Not enough room on the disk: this needs about 42 GB, and 3 GB are free.") and not refused.state["running"]
    assert not store["test.dump_wished"] and not _next_start(job, store).state["running"] and not loader.loads


@pytest.mark.parametrize("ends", ["it fails", "it is up to date", "Delete"])
def test_a_wish_is_over_with_its_job_and_with_a_delete(monkeypatch, ends):
    loader = _Loader("_night_loader_wish_over", latest="v2", loaded=None)
    job, store = _job(monkeypatch, loader)
    monkeypatch.setattr(loader, "delete_dump", lambda: {}, raising=False)
    monkeypatch.setattr(loader, "download_and_load",
                        lambda *a, **k: 1 / 0 if ends == "it fails" else {}, raising=False)
    if ends == "Delete":
        store["test.dump_wished"] = True
        job.delete()
    else:
        job.start()
        assert _until(lambda: not job.state["running"] and not dump_job._line)
        assert bool(job.state["error"]) is (ends == "it fails")
    assert store["test.dump_wished"] is False


def test_a_wish_the_database_cannot_end_stops_neither_its_row_nor_the_next_job(monkeypatch):
    loader = _Loader("_night_loader_wish_lost", latest="v2", loaded=None)
    job, _store = _job(monkeypatch, loader)
    other = _Loader("_night_loader_wish_next", latest="v2", loaded=None)
    beside, _ = _job(monkeypatch, other)

    def gone(*a, **k):
        job._read = lambda key: 1 / 0
        raise RuntimeError("the database gives no connection")
    monkeypatch.setattr(loader, "download_and_load", gone, raising=False)
    load_meter.listening.set(True)
    try:
        job.start()
        beside.start()
    finally:
        load_meter.listening.set(False)
    assert _until(lambda: other.loads and not dump_job._line)
    assert not job.state["running"] and job.state["error"] == "the database gives no connection"


def test_a_current_dump_is_said_up_to_date_and_nothing_is_queued(monkeypatch):
    loader = _Loader("_night_loader_current", latest="v2", loaded="v2")
    job, store = _job(monkeypatch, loader)
    job.nightly_check(until=time.time() + 60)
    assert store["test.last_check"]["outcome"] == "current"
    assert not job.state["running"] and loader.loads == []


def test_the_night_says_the_newest_could_not_be_loaded_only_of_the_newest(monkeypatch):
    """The check did not fail: the version it found is one whose archive could
    not be loaded. One kept of an older version stops the same night, and says
    nothing of the newest."""
    loader = _Loader("_night_loader_refused", latest="v2", loaded="v1")
    job, store = _job(monkeypatch, loader)
    until = time.time() + 60
    for bad, said in (({"version": "v2", "at": 0, "kept": False}, "refused"),
                      ({"version": "v2", "at": until, "kept": True}, "refused"),
                      ({"version": "v1b", "at": until, "kept": True}, "failed")):
        store["test.dump_refused"] = bad
        assert job.nightly_check(until=until) is False
        assert store["test.last_check"]["outcome"] == said
    assert loader.loads == [] and not job.state["running"]


def test_a_night_with_no_room_for_the_newer_dump_is_said_once_and_fetches_nothing(monkeypatch):
    """An update asks for more free space since H6 of PRECHECK-1: a node an
    automatic update used to fit is refused — in the row, by its figure, and
    in "Nightly check", once a window, before the mirror is asked for more
    than its version."""
    loader = _Loader("_night_loader_no_room", latest="v2", loaded="v1")
    loader.disk_budget = lambda: {"can_fit": False, "required_gb": 21, "free_gb": 14.0}
    asked = []
    loader.latest_version = lambda: asked.append(1) or "v2"
    job, store = _job(monkeypatch, loader)
    store.update({"test.auto_update": True, dump_job.WINDOW_HOURS: 4, dump_job.WINDOW_ZONE: "UTC",
                  dump_job.WINDOW_START: datetime.now(timezone.utc).hour})
    night = dump_job.NightlyCheck([job], store.get)
    for _ in range(3):
        night._pass()
    assert len(asked) == 1 and loader.loads == [] and not job.state["running"]
    assert store["test.last_check"]["outcome"] == "no_room"
    row = job.section()
    assert row["update"]["error"] == (
        "Not enough room on the disk: this needs about 21 GB, and 14.0 GB are free.")
    assert row["last_check"]["outcome"] == "no_room" and row["loaded"] and not row["cut"]


def test_a_job_whose_window_ended_before_it_began_does_not_begin(monkeypatch):
    """Queued behind the other family's load past the window's end."""
    loader = _Loader("_night_loader_late", latest="v2", loaded="v1")
    job, store = _job(monkeypatch, loader)
    store["test.last_check"] = {"at": "2026-12-01T01:00:00+00:00", "outcome": "newer"}
    job._until = time.time() - 1
    job.run(False)
    assert loader.loads == [] and not job.state["running"] and not job.state["error"]
    assert store["test.last_check"] == {"at": "2026-12-01T01:00:00+00:00", "outcome": "deferred"}


def test_the_windows_end_lets_go_of_a_job_waiting_for_the_music_to_begin(monkeypatch):
    """Queued at 06:59, the music on: at 07:00 the nightly check's thread
    wakes at the window's end and the job leaves unbegun."""
    loader = _Loader("_night_loader_music", latest="v2", loaded="v1")
    job, store = _job(monkeypatch, loader)
    store["test.auto_update"] = True
    store["test.last_check"] = {"at": "x", "outcome": "newer"}
    end = time.time() + 0.5

    class _Short(dump_job.Window):
        def around(self, now):
            return (end - 3600, end) if now < end else (end + 86400, end + 86400 + 3600)

    load_meter.listening.set(True)
    job._until = end
    t = threading.Thread(target=job.run, args=(False,), daemon=True)
    t.start()
    assert _until(lambda: job.state["waiting"])
    n = dump_job.NightlyCheck((), _settings(3, 4))
    monkeypatch.setattr(n, "window", lambda: _Short(3, 1, "UTC"))
    n._jobs = (job,)
    monkeypatch.setattr(job, "nightly_check", lambda until: True)    # the job it queued
    n.start()
    try:
        t.join(WAIT)
        assert not t.is_alive() and loader.loads == []
        assert store["test.last_check"]["outcome"] == "deferred"
    finally:
        n.stop()


# ── the quiet hours (QUIET-PI-1) ─────────────────────────────────────────────

def test_a_window_the_person_never_set_opens_at_the_quiet_hours_end_in_their_zone():
    quiet = load_meter.Window(23, 9, KYIV)
    values = {dump_job.WINDOW_START: None, dump_job.WINDOW_HOURS: 4, dump_job.WINDOW_ZONE: "UTC"}
    n = dump_job.NightlyCheck((), values.get, quiet=lambda: quiet)
    w = n.window()
    assert (w.start, w.hours, w.zone) == (8, 4, KYIV)
    assert w.around(_utc(2026, 12, 1, 12)) == (_utc(2026, 12, 2, 6), _utc(2026, 12, 2, 10))
    # No hours kept: 03:00 in the window's own zone; a window the person set: theirs
    n = dump_job.NightlyCheck((), values.get)
    assert (n.window().start, n.window().zone) == (3, "UTC")
    values[dump_job.WINDOW_START] = 1
    n = dump_job.NightlyCheck((), values.get, quiet=lambda: quiet)
    assert (n.window().start, n.window().zone) == (1, "UTC")


@pytest.fixture
def quiet_hours():
    load_meter.listening.set_quiet("08:00")
    yield load_meter.listening
    load_meter.listening.set_quiet(None)


def test_a_job_queued_in_the_quiet_hours_begins_at_their_end_and_says_until_when(monkeypatch, quiet_hours):
    """A window the person set at 07:00 for four hours, the hours ending at
    08:00: the job queued at 07:00 waits, its row says so, and begins at 08:00."""
    loader = _Loader("_night_loader_quiet", latest="v2", loaded="v1")
    job, store = _job(monkeypatch, loader)
    job._until = time.time() + 60
    t = threading.Thread(target=job.run, args=(False,), daemon=True)
    t.start()
    assert _until(lambda: job.state["progress"] == "Waits for the quiet hours to end at 08:00")
    assert job.state["phase"] == "queued" and not job.load_active() and loader.loads == []
    ended = time.time()
    quiet_hours.set_quiet(None)
    t.join(WAIT)
    assert loader.loads and loader.loads[0] >= ended and job.state["phase"] == "done"


def test_a_job_queued_for_a_window_inside_the_quiet_hours_never_begins(monkeypatch, quiet_hours):
    """A window the person set wholly inside the hours: its end lets the job
    go unbegun, as the music's would (NightlyCheck interrupts the switch)."""
    loader = _Loader("_night_loader_inside", latest="v2", loaded="v1")
    job, store = _job(monkeypatch, loader)
    store["test.last_check"] = {"at": "x", "outcome": "newer"}
    end = time.time() + 0.3
    job._until = end
    t = threading.Thread(target=job.run, args=(False,), daemon=True)
    t.start()
    assert _until(lambda: job.state["waiting"])
    while time.time() < end:
        time.sleep(0.01)
    quiet_hours.interrupt()                     # the window's end, as NightlyCheck says it
    t.join(WAIT)
    assert not t.is_alive() and loader.loads == []
    assert store["test.last_check"]["outcome"] == "deferred"


def test_a_load_under_way_holds_at_its_next_item_when_the_hours_begin(monkeypatch, quiet_hours):
    hold = dump_job.Music(types.SimpleNamespace(_paused=lambda held: None, _said=lambda line: None,
                                                in_hand=dump_job._Load()))
    assert hold.due()
    quiet_hours.set_quiet(None)
    assert not hold.due() and hold() is False


def test_a_window_set_to_follow_the_hours_follows_them_again(routes):
    """"Stays open" on a window whose start was never set sends no start:
    stored as none, the window opens at the hours' end still."""
    s = routes.s
    s.put_dump_window(s.DumpWindow(start=None, hours=6, zone="Europe/Kyiv"))
    assert routes.store["dumps.window_start"] is None and routes.store["dumps.window_hours"] == 6
    n = dump_job.NightlyCheck((), routes.store.get, quiet=lambda: load_meter.Window(23, 9, KYIV))
    assert (n.window().start, n.window().hours) == (8, 6)


def test_the_window_row_says_when_the_window_lies_inside_the_hours(routes, monkeypatch):
    s = routes.s
    monkeypatch.setattr(s.time, "time", lambda: _utc(2026, 12, 1, 12))
    monkeypatch.setattr(s, "quiet_window", lambda: load_meter.Window(23, 9, KYIV))
    for start, hours, inside in ((3, 4, True), (7, 4, False), (8, 4, False), (22, 2, False)):
        monkeypatch.setattr(s.nightly, "window", lambda: dump_job.Window(start, hours, KYIV))
        state = s._window_state()
        assert state["inside_quiet"] is inside, (start, hours)
    routes.store["dumps.window_start"] = 3
    assert s._window_state()["start_set"] is True
    # Never set, the start is the default's — the quiet hours' end, now or
    # once they are kept: "Stays open" sends none
    del routes.store["dumps.window_start"]
    assert s._window_state()["start_set"] is False


# ── the music ────────────────────────────────────────────────────────────────

@pytest.fixture
def hqplayer_here(monkeypatch):
    """The fake HQPlayer here: the manager told what HQPlayer on this machine
    does, as its status thread tells it; `play()` / `stop()`."""
    from playback.manager import PlaybackManager
    monkeypatch.setattr(PlaybackManager, "_schedule_persist", lambda self: None)
    monkeypatch.setattr(settings, "hqplayer_host", "127.0.0.1")
    mgr = PlaybackManager()
    mgr._active = types.SimpleNamespace(id="hqplayer", label="hqplayer")

    def say(state):
        mgr._push_status({"output": {"type": "test"}, "state": state})
    return SimpleNamespace(play=lambda: say("playing"), stop=lambda: say("stopped"))


def test_a_statistics_load_waits_between_its_tables_while_hqplayer_plays_here(tmp_path, monkeypatch, hqplayer_here):
    zstandard = pytest.importorskip("zstandard")
    L = pytest.importorskip("lb_dump_load")
    path = tmp_path / "tables.tar"
    with tarfile.open(path, mode="w") as tar:
        for name, _, _ in L._TEXTS:
            text = zstandard.compress(b"a row\n")
            info = tarfile.TarInfo(name)
            info.size = len(text)
            tar.addfile(info, io.BytesIO(text))
    copies = []

    class Cur:
        rowcount = 1

        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, *a): pass

        def copy_expert(self, sql, fh):
            assert fh.read(-1) == b"a row\n"
            copies.append(time.monotonic())
            if len(copies) == 1:
                hqplayer_here.play()

    class Conn:
        def cursor(self): return Cur()

    loader = types.ModuleType("_night_lb_loader")
    loader.disk_budget, loader.cut_short = lambda: {"can_fit": True}, lambda: False

    def load(progress, force, hold):
        progress({"phase": "loading", "pct": 0})
        return L._fill(Conn(), str(path), "20261215-000003", progress, hold)
    loader.download_and_load = load
    monkeypatch.setitem(sys.modules, loader.__name__, loader)
    job = dump_job.DumpJob("test", loader.__name__, "test", read=lambda k: None,
                           write=lambda k, v: None, notify=lambda: None)
    t = threading.Thread(target=job.run, args=(False,), daemon=True)
    t.start()
    assert _until(lambda: job.state["waiting"])
    assert job.state["progress"] == load_meter.LISTENING_WAIT
    assert job.state["phase"] == "loading" and job.load_active()   # half loaded: the scan still defers
    time.sleep(0.2)
    assert len(copies) == 1
    stopped = time.monotonic()
    hqplayer_here.stop()
    t.join(WAIT)
    assert len(copies) == 2 and copies[1] >= stopped
    assert not job.state["waiting"] and job.state["error"] is None


# ── the download ─────────────────────────────────────────────────────────────

BODY = os.urandom(3 << 20)


@pytest.fixture
def mirror():
    """`fails`: the status it answers with instead of the file."""
    m = SimpleNamespace(seen=[], fails=None)

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            rng = self.headers.get("Range")
            m.seen.append(rng)
            if m.fails:
                return self.send_error(m.fails)
            start = int(rng.removeprefix("bytes=").split("-")[0]) if rng else 0
            self.send_response(206 if rng else 200)
            self.send_header("Content-Length", str(len(BODY) - start))
            self.end_headers()
            self.wfile.write(BODY[start:])

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    m.url = f"http://127.0.0.1:{server.server_port}/dump"
    yield m
    server.shutdown()
    server.server_close()


class _Hold(dump_job.dump_common.Hold):
    """Music for the first `chunks` reads of the download, then none."""

    def __init__(self, chunks):
        self.left, self.waits = chunks, 0

    def due(self):
        self.left -= 1
        return self.left == 0

    def __call__(self):
        self.waits += 1
        return False


def test_a_download_closes_its_connection_for_the_music_and_resumes_by_range(tmp_path, mirror):
    import dump_common
    hold = _Hold(chunks=1)
    path = tmp_path / "dump.tar"
    dump_common.download_resumable(mirror.url, str(path), label="test", attempts=1, hold=hold)
    assert path.read_bytes() == BODY
    assert mirror.seen[0] is None and mirror.seen[1] == f"bytes={1 << 18}-"
    assert hold.waits == 2                       # before each connection; attempts=1 was not spent


class _Line:
    """A mirror behind a line: `script(n)` says of the n-th connection its
    bytes a second (None: no limit) and the bytes after which it drops (None:
    never; 0: before any). Its time is the clock the download reads."""

    def __init__(self, monkeypatch, size, script, resumes=True):
        import dump_common
        self.now, self.starts, self.waits = 0.0, [], []
        line = self

        class Clock:
            @staticmethod
            def monotonic(): return line.now

            @staticmethod
            def sleep(seconds):
                line.waits.append(seconds)
                line.now += seconds
        monkeypatch.setattr(dump_common, "time", Clock)
        httpx = pytest.importorskip("httpx")

        class Response:
            def __init__(self, start):
                self.pace, self.drops = script(len(line.starts))
                self.start, self.status_code = start, 206 if start else 200
                self.headers = {"Content-Length": str(size - start)}
                line.starts.append(start)

            def __enter__(self): return self

            def __exit__(self, *_): return False

            def raise_for_status(self): pass

            def iter_bytes(self, chunk):
                sent = 0
                while self.start + sent < size:
                    if self.drops is not None and sent + chunk > self.drops:
                        raise httpx.ReadError("the line dropped")
                    part = min(chunk, size - self.start - sent)
                    line.now += part / self.pace if self.pace else 0
                    sent += part
                    yield bytes(part)
        monkeypatch.setattr(httpx, "stream", lambda method, url, headers, **kw: Response(
            int(headers["Range"].removeprefix("bytes=").split("-")[0]) if resumes and "Range" in headers else 0))


MB = 1_000_000


def test_a_line_that_drops_again_and_again_still_brings_the_whole_file(tmp_path, monkeypatch):
    """H3 of PRECHECK-1: five drops, however far apart, failed a download of
    7 GB; a try that took the file further starts the count anew."""
    import dump_common
    path = tmp_path / "dump.tar"
    line = _Line(monkeypatch, 40 * MB, lambda n: (None, 3 * MB))
    dump_common.download_resumable("http://mirror/dump", str(path), label="test")
    assert path.stat().st_size == 40 * MB and len(line.starts) > 10


def test_tries_in_a_row_that_bring_nothing_end_the_download(tmp_path, monkeypatch):
    import dump_common
    httpx = pytest.importorskip("httpx")
    path = tmp_path / "dump.tar"
    # twice something, then nothing any more
    line = _Line(monkeypatch, 40 * MB, lambda n: (None, 3 * MB if n < 2 else 0))
    with pytest.raises(httpx.ReadError):
        dump_common.download_resumable("http://mirror/dump", str(path), label="test")
    assert len(line.starts) == 2 + 5
    assert line.waits == [3, 3, 3, 6, 12, 24]          # a computer just woken has its network late


def test_a_mirror_that_starts_over_each_time_does_not_hold_a_download_for_ever(tmp_path, monkeypatch):
    """Bytes that take the file no further than it was are nothing brought."""
    import dump_common
    httpx = pytest.importorskip("httpx")
    line = _Line(monkeypatch, 40 * MB, lambda n: (None, 3 * MB), resumes=False)
    with pytest.raises(httpx.ReadError):
        dump_common.download_resumable("http://mirror/dump", str(tmp_path / "dump.tar"), label="test")
    assert len(line.starts) == 1 + 5


@pytest.mark.parametrize("pace,most", [(0.5, 2), (0.3, 4), (0.05, 11)])
def test_a_slow_line_is_no_fault(tmp_path, monkeypatch, pace, most):
    """0.6 MB/s was the least a line had to give: under it the download
    changed its connection five times and failed."""
    import dump_common
    path = tmp_path / "dump.tar"
    size = int(pace * MB * 600)                                 # ten minutes of it
    line = _Line(monkeypatch, size, lambda n: (pace * MB, None))
    dump_common.download_resumable("http://mirror/dump", str(path), label="test")
    assert path.stat().st_size == size
    path.unlink()
    assert len(line.starts) <= most and line.waits == []


def test_a_connection_that_trickles_is_left_for_another(tmp_path, monkeypatch):
    import dump_common
    path = tmp_path / "dump.tar"
    trickles = (0, 2, 3)
    line = _Line(monkeypatch, 200 * MB, lambda n: (0.01 * MB, None) if n in trickles
                 else (1.3 * MB, 90 * MB if n == 1 else None))
    dump_common.download_resumable("http://mirror/dump", str(path), label="test")
    assert path.stat().st_size == 200 * MB
    assert len(line.starts) == 5 and line.now < 400
    path.unlink()


def _fetching(monkeypatch, name, url, path):
    """A job whose load is this download, and the room it is let into."""
    import dump_common
    loader = _Loader(name, latest="v2", loaded="v1")
    loader.room = {"can_fit": True, "required_gb": 9, "free_gb": 10}
    loader.disk_budget = lambda *ahead: loader.room
    loader.download_and_load = lambda progress, force, hold: dump_common.download_resumable(
        url, str(path), progress, label="test", hold=hold)
    return (loader, *_job(monkeypatch, loader))


def _waits(job) -> bool:
    return job.state["progress"] == "Waiting for the network · resumes when the server answers"


def test_a_mirror_that_does_not_answer_is_waited_for_until_a_word_of_the_network(tmp_path, monkeypatch, mirror):
    """A laptop woken with no network: after 45 s, or one 503, the download of a first evening had failed, and
    nothing went on with it."""
    import dump_common
    import seed_import
    monkeypatch.setattr(dump_common, "RETRY_WAIT_S", 60.0)          # the word alone ends a wait here
    monkeypatch.setattr(dump_job, "_word", threading.Event(), raising=False)
    path = tmp_path / "dump.tar"
    path.write_bytes(BODY[:1 << 20])
    monkeypatch.setattr("desktop.config_manager.TAIL", 0)
    loader, job, _store = _fetching(monkeypatch, "_night_loader_503", mirror.url, path)
    mirror.fails = 503
    job.start()
    for tries in range(1, 9):                                       # more than the five of a load by hand
        assert _until(lambda: _waits(job) and len(mirror.seen) == tries), (tries, job.state)
        assert job.state["running"] and job.state["waiting"] and not job.load_active()    # the canon goes on
        assert mirror.seen[-1] == f"bytes={1 << 20}-"
        if tries == 8:
            mirror.fails = None
        seed_import.internet_answers()
    assert _until(lambda: not job.state["running"])
    assert job.state["error"] is None and path.read_bytes() == BODY


def test_the_wait_for_a_mirror_grows_to_minutes_and_ends_by_itself(monkeypatch):
    import dump_common
    httpx = pytest.importorskip("httpx")
    waits, answers = [], [httpx.ConnectError("no name"), None, httpx.HTTPStatusError(
        "busy", request=None, response=SimpleNamespace(status_code=502))] + [None] * 8 + ["the newest"]

    class Waits(dump_common.Hold):
        def offline(self, seconds):
            waits.append(seconds)
            return True

    def ask():
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer
    assert dump_common.answered(ask, Waits()) == "the newest"
    assert waits == [3, 6, 12, 24, 48, 96, 192, 300, 300, 300, 300]


def test_the_version_and_its_checksum_are_waited_for_too(monkeypatch):
    """The job queued behind the other family's comes to its turn with the network gone."""
    from contextlib import nullcontext
    loader = pytest.importorskip("mb_dump_load")
    httpx = pytest.importorskip("httpx")
    asked, waits = [], []

    class Waits(loader.dump_common.Hold):
        def offline(self, seconds):
            waits.append(asked[-1])
            return True

    def answers(what, *in_turn):
        in_turn = list(in_turn)

        def ask(*a, **k):
            asked.append(what)
            answer = in_turn.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        return ask
    busy = httpx.HTTPStatusError("busy", request=None, response=SimpleNamespace(status_code=503))
    for attr, value in {
            "latest_version": answers("version", None, None, "20261215-000000"), "loaded_version": lambda: None,
            "expected_sha256": answers("checksum", busy, "5a", "5a"), "load_cut": lambda: None,
            "cut_on_disk": lambda: None, "stats": lambda: {"loaded": False},
            "load_lock": lambda *a: nullcontext(lambda: None),
            "download": answers("archive", RuntimeError("here the download begins"))}.items():
        monkeypatch.setattr(loader, attr, value)
    with pytest.raises(RuntimeError, match="here the download begins"):
        loader.download_and_load(hold=Waits())
    assert waits == ["version", "version", "checksum"]


@pytest.mark.parametrize("fails, tries, says", [
    (404, 1, "^The statistics made for this version of Sautium are no longer offered. Update Sautium.$"),
    (410, 1, "^The statistics made for this version of Sautium are no longer offered. Update Sautium.$"),
    (503, 5, "^could not reach the server that has the statistics$"),
    (403, 1, "^could not reach the server that has the statistics$"),
    (416, 1, "^could not reach the server that has the statistics$")])
def test_a_package_that_is_gone_is_said_to_be_and_silence_is_silence(monkeypatch, mirror, tmp_path, fails, tries, says):
    """The last three are kept: a Sautium of a year ago names one that left the server. Any other refusal was the
    library's own words, with the address and a link to a manual; a 416 to who asked for the whole file, no file."""
    lb = pytest.importorskip("lb_dump_load")
    monkeypatch.setattr(lb, "alone", contextlib.nullcontext)
    monkeypatch.setattr(lb, "_DATA", str(tmp_path))
    monkeypatch.setattr(dump_job.dump_common, "RETRY_WAIT_S", 0.0)
    mirror.fails = fails
    with pytest.raises(Exception, match=says) as said:
        lb.download({"version": "20261215-000003", "url": mirror.url, "sha256": "0" * 64})
    assert dump_job.dump_common.silent(said.value) is (fails not in (404, 410)) and len(mirror.seen) == tries


def test_a_file_that_goes_while_the_rest_of_it_is_asked_for_is_fetched_from_the_beginning(monkeypatch, mirror, tmp_path):
    """Another process loaded it meanwhile and took it away: the 416 read as "whole", and what reads it found no file."""
    common = dump_job.dump_common
    path = tmp_path / "dump.tar"
    path.write_bytes(BODY)
    monkeypatch.setattr("desktop.config_manager._written_here", {str(path)})
    mirror.fails = 416
    httpx = pytest.importorskip("httpx")
    asked = httpx.stream

    def stream(*a, **k):
        if k["headers"].get("Range"):
            path.unlink()
        else:
            mirror.fails = None
        return asked(*a, **k)
    monkeypatch.setattr(httpx, "stream", stream)
    common.download_resumable(mirror.url, str(path), label="x")
    assert path.read_bytes() == BODY and mirror.seen == [f"bytes={len(BODY)}-", None]


@pytest.mark.parametrize("fails, tries", [(404, 1), (503, 3)])
def test_only_a_mirror_that_does_not_answer_has_no_version(monkeypatch, mirror, fails, tries):
    """A 404 is an answer: waited for, it would be waited for for good."""
    httpx = pytest.importorskip("httpx")
    loader = pytest.importorskip("mb_dump_load")
    monkeypatch.setattr(loader, "_METABRAINZ", mirror.url)
    monkeypatch.setattr(loader, "_mirrors_version", lambda: None)
    monkeypatch.setattr(loader, "time", SimpleNamespace(sleep=lambda s: None))
    mirror.fails = fails
    if fails == 404:
        with pytest.raises(httpx.HTTPStatusError, match="404"):
            loader.latest_version()
    else:
        assert loader.latest_version() is None
    assert len(mirror.seen) == tries


def _a_certificate_of_another():
    import ssl
    httpx = pytest.importorskip("httpx")
    e = httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED]")
    e.__cause__ = OSError()
    e.__cause__.__cause__ = ssl.SSLCertVerificationError("self-signed certificate")
    return e


@pytest.mark.parametrize("fails", [404, "a full disk", "a certificate of another"])
def test_what_is_no_silence_of_the_mirror_fails_at_once_with_its_reason(tmp_path, monkeypatch, mirror, fails):
    import errno
    httpx = pytest.importorskip("httpx")
    _loader, job, _store = _fetching(monkeypatch, "_night_loader_404", mirror.url, tmp_path / "dump.tar")
    if fails == 404:
        mirror.fails = 404
    else:
        e = OSError(errno.ENOSPC, "No space left on device") if fails == "a full disk" else _a_certificate_of_another()
        monkeypatch.setattr(httpx, "stream", lambda *a, **k: (mirror.seen.append(None), (_ for _ in ()).throw(e)))
    job.start()
    assert _until(lambda: not job.state["running"]), job.state
    assert len(mirror.seen) == 1
    assert {404: "404", "a full disk": "No space left"}.get(fails, "CERTIFICATE") in job.state["error"]


def test_the_room_is_asked_again_after_the_wait(tmp_path, monkeypatch, mirror):
    loader, job, _store = _fetching(monkeypatch, "_night_loader_room", mirror.url, tmp_path / "dump.tar")
    mirror.fails = 503
    job.start()
    assert _until(lambda: _waits(job))
    loader.room, mirror.fails = {"can_fit": False, "required_gb": 9, "free_gb": 2}, None
    dump_job.network_answers()
    assert _until(lambda: not job.state["running"])
    assert "Not enough room" in job.state["error"] and not (tmp_path / "dump.tar").exists()


@pytest.mark.parametrize("asked", [False, True], ids=["the night's", "a person asks for it too"])
def test_a_nights_download_waits_for_its_mirror_to_the_windows_end(tmp_path, monkeypatch, mirror, asked):
    import dump_common
    monkeypatch.setattr(dump_common, "RETRY_WAIT_S", 0.1)
    loader, job, store = _fetching(monkeypatch, "_night_loader_late", mirror.url, tmp_path / "dump.tar")
    mirror.fails = 503
    end = time.time() + 1.0
    assert job.nightly_check(until=end)
    assert _until(lambda: _waits(job))
    if asked:
        with pytest.raises(dump_job.DumpBusy):
            job.start()
        assert not _until(lambda: not job.state["running"], 2.5) and store["test.last_check"]["outcome"] == "newer"
        mirror.fails = None
        dump_job.network_answers()
    assert _until(lambda: not job.state["running"], 10)
    assert job.state["error"] is None and time.time() >= end
    assert store["test.last_check"]["outcome"] == ("newer" if asked else "unreachable")
    assert (tmp_path / "dump.tar").exists() == asked


def test_a_checksum_is_held_between_its_blocks(tmp_path):
    import dump_common
    path = tmp_path / "f"
    path.write_bytes(os.urandom(9 << 20))
    hold = _Hold(chunks=0)
    assert dump_common.sha256_file(str(path), hold=hold) == hashlib.sha256(path.read_bytes()).hexdigest()
    assert hold.waits == 4                       # three blocks and the end


# ── a table, an index, an ANALYZE: between transactions ─────────────────────

def test_the_catalogue_load_waits_between_its_transactions_under_its_lock(scratch_dsn, tmp_path,
                                                                           monkeypatch):
    import db_pool
    import psycopg2
    mb = pytest.importorskip("mb_dump_load")
    pool = db_pool.WaitedPool(1, 4, dsn=scratch_dsn)
    monkeypatch.setattr(db_pool, "_pool", pool)
    monkeypatch.setattr(mb, "_DATA", str(tmp_path))
    row = b"1\t7a0e6a7c-0000-4000-8000-000000000001\tUkraine\t1\t0\t\\N\t\\N\t\\N\t\\N\t\\N\t\\N\t\\N\tf\t\n"
    with tarfile.open(tmp_path / "mbdump-20261201-000000.tar.bz2", "w:bz2") as tar:
        info = tarfile.TarInfo("mbdump/area")
        info.size = len(row)
        tar.addfile(info, io.BytesIO(row))
    watcher = psycopg2.connect(scratch_dsn)
    watcher.autocommit = True
    states = []

    class Hold(mb.dump_common.Hold):
        def __call__(self):
            with watcher.cursor() as cur:
                cur.execute("SELECT a.state FROM pg_locks l JOIN pg_stat_activity a USING (pid) "
                            "WHERE l.locktype = 'advisory' AND l.objid = %s AND l.granted",
                            (mb.MB_LOAD_LOCK_KEY,))
                states.append([r[0] for r in cur.fetchall()])
            return False

    try:
        mb.stream_load("mbdump", "20261201-000000", tables=[("mb_area", "area")], hold=Hold())
        with watcher.cursor() as cur:
            cur.execute("SELECT name FROM mb_area")
            assert cur.fetchall() == [("Ukraine",)]
    finally:
        watcher.close()
        pool.closeall()
    # Before the table the loader's session holds the lock idle, never idle in
    # a transaction; before the ANALYZE the lock is given back. Between the
    # COPY and the table's last index nothing waits: a machine switched off in
    # a night's wait there kept the table without its indexes (H5 of PRECHECK-1)
    assert states == [["idle"], []]


def test_the_catalogue_is_downloaded_and_verified_before_its_lock_is_taken(monkeypatch, tmp_path):
    mb = pytest.importorskip("mb_dump_load")
    steps = []
    monkeypatch.setattr(mb, "expected_sha256", lambda v, a: f"the sum of {a}")
    monkeypatch.setattr(mb, "download", lambda v, a, cb, hold, expected: steps.append(("download", a)) or a)
    monkeypatch.setattr(mb, "_look", lambda a, v, cb, hold, in_process: steps.append(("look", a)))
    monkeypatch.setattr(mb, "stream_load", lambda a, v, cb, locked, hold, anew, last: steps.append(("load", a)))
    monkeypatch.setattr(mb, "stats", lambda: {"loaded": False, "cut": False, "begun_bytes": 0})
    monkeypatch.setattr(mb, "load_cut", lambda: None)
    monkeypatch.setattr(mb, "record_load", lambda *a: None)
    genres = types.ModuleType("canon.genres")
    genres.refresh_album_mb_genres = lambda cb: None
    content = types.ModuleType("canon.content")
    content.WAKE_OWNED_SQL = "the owned artists woken"
    if "canon" not in sys.modules:
        monkeypatch.setitem(sys.modules, "canon", types.ModuleType("canon"))
    monkeypatch.setitem(sys.modules, "canon.genres", genres)
    monkeypatch.setitem(sys.modules, "canon.content", content)
    monkeypatch.setitem(sys.modules, "mb_answers", types.SimpleNamespace(ask_genre_list=lambda: None))
    monkeypatch.setattr("db_pool.db_execute", lambda *a, **k: None)

    @contextlib.contextmanager
    def transaction():
        yield SimpleNamespace(execute=lambda *a: None, rowcount=0)
    monkeypatch.setattr("db_pool.transaction", transaction)
    monkeypatch.setattr(mb, "VERSION_PATH", str(tmp_path / "VERSION"))
    mb._full_load("v", lambda u: None, lambda: steps.append(("lock",)), dump_common_hold())
    archives = mb._archives()
    # ...and looked at, every one before the first is loaded
    assert steps == [*(("download", a) for a in archives), *(("look", a) for a in archives), ("lock",),
                     *(("load", a) for a in archives)]


def dump_common_hold():
    import dump_common
    return dump_common.NO_HOLD


# ── the routes ───────────────────────────────────────────────────────────────

@pytest.fixture
def routes(monkeypatch):
    s = pytest.importorskip("routers.settings")
    store, woke = {}, []
    monkeypatch.setattr(s, "_write", store.__setitem__)
    monkeypatch.setattr(s, "_read", lambda k: store.get(k, s._DEFAULTS.get(k)))
    monkeypatch.setattr(s.nightly, "changed", lambda: woke.append(True))
    monkeypatch.setattr(s.mb_job, "section", lambda: {})
    monkeypatch.setattr(s, "quiet_window", lambda: None)
    return SimpleNamespace(s=s, store=store, woke=woke)


def test_the_window_is_saved_with_the_browsers_zone_and_wakes_the_check(routes):
    s = routes.s
    assert s.put_dump_window(s.DumpWindow(start=1, hours=6, zone="Europe/Kyiv")) == {"success": True}
    assert routes.store == {"dumps.window_start": 1, "dumps.window_hours": 6,
                            "dumps.window_zone": "Europe/Kyiv"} and routes.woke
    for bad in ({"start": 24, "hours": 4}, {"start": 3, "hours": 0}, {"start": 3, "hours": 13},
                {"start": 3, "hours": 4, "zone": "../etc/passwd"}, {"start": 3, "hours": 4, "zone": "a b"}):
        with pytest.raises(Exception):
            s.DumpWindow(**bad)


def test_the_first_switch_on_reads_the_window_in_the_browsers_zone(routes):
    s = routes.s
    s._dump_prefs(s.mb_job, s.DumpPrefs(auto_update=True, zone="Europe/Kyiv"))
    assert routes.store["dumps.window_zone"] == "Europe/Kyiv" and routes.woke
    # A zone the person chose with the window is never written over by a switch
    s._dump_prefs(s.mb_job, s.DumpPrefs(auto_update=True, zone="America/New_York"))
    assert routes.store["dumps.window_zone"] == "Europe/Kyiv"


def test_a_switch_turned_off_saves_no_zone(routes):
    s = routes.s
    s._dump_prefs(s.mb_job, s.DumpPrefs(auto_update=False, zone="Europe/Kyiv"))
    assert routes.store == {"musicbrainz.auto_update": False}


def test_the_screen_names_the_zone_by_its_offset_never_by_the_machines_word(routes, monkeypatch):
    """A Ukrainian Windows words its zone "Фінляндія (зима)" (B-252): no such
    word reaches the screen — the window's next opening and its offset then."""
    s = routes.s
    monkeypatch.setattr(s.time, "strftime", lambda *a: "Фінляндія (зима)")
    monkeypatch.setattr(s.time, "time", lambda: _utc(2026, 12, 1, 12))
    monkeypatch.setattr(s.nightly, "window", lambda: dump_job.Window(3, 4, KYIV))
    state = s._window_state()
    assert "Фінляндія" not in json.dumps(state, ensure_ascii=False) and "machine_zone" not in state
    assert (state["opens_at"], state["opens_utc_offset_min"]) == ("2026-12-02T01:00:00+00:00", 120)


# ── the classes ──────────────────────────────────────────────────────────────

def test_the_window_is_the_persons_and_travels_with_the_node():
    """The hours a person does not use the node, in their time zone: their
    use, not the machine's — a restore onto another machine keeps them, and
    the merge of their own life data takes them."""
    from desktop import node_backup as nb
    import life_merge
    window = {dump_job.WINDOW_START, dump_job.WINDOW_HOURS, dump_job.WINDOW_ZONE}
    assert window <= nb.PERSON_SETTINGS and window <= life_merge.SETTINGS_ALLOWLIST
    assert {"musicbrainz.last_check", "listenbrainz.last_check"} <= nb.PERSON_SETTINGS
