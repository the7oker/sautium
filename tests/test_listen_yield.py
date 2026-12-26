"""While HQPlayer plays on this machine the node's background work waits at
its next item and goes on at the stop (LISTEN-YIELD-1).

- The one switch (desktop/p2p/load_meter.listening) is set where every
  status the node says passes (PlaybackManager._push_status): HQPlayer here
  playing, starting a track or building its filters, or lent to a job that
  plays through it. Paused, stopped or gone, an HQPlayer on another machine,
  the browser, a DLNA renderer and the built-in player change nothing.
- Background enrichment holds at every item's seam — the canonize step
  before it takes the canon's lock — and says so; its stop ends a hold, and
  its interval is one wait a stop ends (no 1 s slices).
- The canon trigger worker, the scrobble canon, the notary and the Home
  ranking hold before their work, and what is asked meanwhile joins it.
- The scan queue leaves the watcher's and the start's rounds waiting and
  takes them at the stop; a person's Scan runs.
- A dump job holds before it begins (between its items too:
  tests/test_dump_night.py); MusicBrainz's queue holds the node's
  own questions and answers a person's; gear research holds before a claim.

No HQPlayer and no database: the switch is driven as the manager drives it,
the work is stand-ins (conftest gives every test a fresh switch)."""

import sys
import threading
import time
import types
from contextlib import contextmanager
from pathlib import Path

import pytest

from config import settings
from desktop.p2p import load_meter

WAIT = 5.0
BACKEND = Path(__file__).resolve().parent.parent / "backend"


def _until(pred, timeout=WAIT) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return False


def _stop_after(seconds: float) -> list:
    """The music stops `seconds` from now, said from another thread as the
    manager's status thread says it: [the moment it stopped]."""
    at = []

    def stop():
        time.sleep(seconds)
        at.append(time.monotonic())
        load_meter.listening.set(False)

    threading.Thread(target=stop, daemon=True).start()
    return at


def _thread(fn, *args):
    out = []
    t = threading.Thread(target=lambda: out.append(fn(*args)), daemon=True)
    t.start()
    return t, out


# ── the definition ─────────────────────────────────────────────────────────

@pytest.fixture
def mgr(monkeypatch):
    from playback.manager import PlaybackManager
    monkeypatch.setattr(PlaybackManager, "_schedule_persist", lambda self: None)
    return PlaybackManager()


def _on(mgr, output_id):
    mgr._active = types.SimpleNamespace(id=output_id, label=output_id)


def _said(mgr, **status) -> bool:
    """One status said by the manager — the switch as it left it."""
    mgr._push_status({"output": {"type": "test"}, **status})
    return load_meter.listening.active


def test_hqplayer_here_playing_starting_or_building_is_listening_and_its_pause_is_not(mgr, monkeypatch):
    monkeypatch.setattr(settings, "hqplayer_host", "127.0.0.1")
    _on(mgr, "hqplayer")
    assert _said(mgr, state="playing")
    assert not _said(mgr, state="paused")
    assert _said(mgr, state="playing")
    assert not _said(mgr, state="stopped")
    assert _said(mgr, state="stopped", starting=True)
    assert _said(mgr, state="stopped", building={"since": 1.0, "silent": True})
    assert not _said(mgr, state="disconnected")
    assert _said(mgr, state="loading")                    # a start waiting for its stream
    # Another controller's track through HQPlayer here while the node's spot
    # stands: presented "stopped", HQPlayer sounding all the same
    assert _said(mgr, state="stopped", source="external", hqplayer_plays=True)


def test_an_hqplayer_elsewhere_and_every_other_output_change_nothing(mgr, monkeypatch):
    monkeypatch.setattr(settings, "hqplayer_host", "192.0.2.10")    # an Embedded box on the LAN
    _on(mgr, "hqplayer")
    assert not _said(mgr, state="playing")
    assert not _said(mgr, state="stopped", building={"since": 1.0, "silent": True})
    monkeypatch.setattr(settings, "hqplayer_host", "127.0.0.1")
    for other in ("browser", "dlna", "local"):
        _on(mgr, other)
        assert not _said(mgr, state="playing"), other


def test_a_job_lent_hqplayer_here_is_listening_and_one_lent_a_remote_one_is_not(mgr, monkeypatch):
    monkeypatch.setattr(settings, "hqplayer_host", "127.0.0.1")
    mgr._active = None                         # a hold detaches the backend
    mgr._hold = {"by": "benchmark", "label": "Benchmark", "progress": None}
    assert _said(mgr, state="stopped")
    monkeypatch.setattr(settings, "hqplayer_host", "192.0.2.10")
    assert not _said(mgr, state="stopped")
    mgr._hold = None
    monkeypatch.setattr(settings, "hqplayer_host", "127.0.0.1")
    assert not _said(mgr, state="stopped")


# ── background enrichment ──────────────────────────────────────────────────

@pytest.fixture
def bg(monkeypatch):
    import background_enrichment as bg
    from routers import settings as settings_router
    monkeypatch.setattr(bg, "_pass_wake", threading.Event())
    monkeypatch.setattr(bg, "_state", {**bg._state, "running": True, "cancel": False, "waiting": None,
                                       "total": dict(bg._state["total"])})
    told = []
    monkeypatch.setattr(settings_router, "notify_library_subscribers", lambda: told.append(1))
    # No database here: the text half's coverage is tests/test_bg_coverage_db.py's
    monkeypatch.setattr(bg, "_count_coverage", lambda: None)
    bg.told = told
    return bg


def test_a_network_step_waits_at_its_seam_says_so_and_goes_on_at_the_stop(bg, monkeypatch):
    ran = []
    monkeypatch.setattr(bg, "_NETWORK_STEPS", (
        ("lyrics", lambda limit: ran.append(time.monotonic()) or {"processed": 0}, 50, "found", False, ()),))
    load_meter.listening.set(True)
    t, _ = _thread(bg._run_network_steps)
    assert _until(lambda: bg.status()["waiting"] == load_meter.LISTENING_WAIT)
    assert ran == [] and bg.told
    stopped = _stop_after(0.1)
    t.join(WAIT)
    assert ran and ran[0] >= stopped[0] and bg.status()["waiting"] is None


def test_in_the_quiet_hours_the_network_steps_run_and_the_heavy_halves_end_at_their_seam(bg, monkeypatch):
    """QUIET-PI-1 § 0.4: a night does not hold the loop's network steps (a
    lyric a track, a paced Last.fm call); the text half stops at its next
    batch, and its seam and the DB steps' end their half."""
    ran = []
    monkeypatch.setattr(bg, "_NETWORK_STEPS", (
        ("lyrics", lambda limit: ran.append(1) or {"processed": 0}, 50, "found", False, ()),))
    load_meter.listening.set_quiet("08:00")
    try:
        bg._run_network_steps()
        assert ran == [1] and bg.status()["waiting"] is None
        assert not bg._seam() and bg._heavy_seam() and bg._model_cancel()
        assert bg._run_db_steps() == {}
    finally:
        load_meter.listening.set_quiet(None)
    assert not bg._heavy_seam() and not bg._model_cancel()


def test_the_loop_says_the_hours_from_their_start_and_again_after_a_music_wait_inside_them(bg):
    """An idle loop's line says until when at the hours' start, not at its
    next pass; a wait for the music that ends inside them gives their line
    back."""
    load_meter.listening.set_quiet("08:00")
    try:
        bg._on_quiet(True)
        assert bg.status()["waiting"] == "Waits for the quiet hours to end at 08:00" and bg.told
        load_meter.listening.set(True)
        t, _ = _thread(bg._seam)
        assert _until(lambda: bg.status()["waiting"] == load_meter.LISTENING_WAIT)
        load_meter.listening.set(False)
        t.join(WAIT)
        assert bg.status()["waiting"] == "Waits for the quiet hours to end at 08:00"
    finally:
        load_meter.listening.set(False)
        load_meter.listening.set_quiet(None)
        bg._db_wake.clear()


def test_a_night_s_pass_defers_the_heavy_halves_says_until_when_and_their_end_runs_them(bg, monkeypatch):
    """The loop in the hours: its network steps, then the line; the hours'
    end wakes it, and that pass runs the text half and the DB steps."""
    from routers import host as host_router
    from routers import support
    passes, daily = [], []
    monkeypatch.setattr(host_router, "check_if_due", lambda: daily.append("host"))
    monkeypatch.setattr(support, "sweep_if_due", lambda: daily.append("desk"))
    monkeypatch.setattr(bg, "_run_network_steps", lambda: passes.append("network") or ({}, False))
    monkeypatch.setattr(bg, "_run_local_model_steps", lambda: passes.append("text") or ({}, False))
    monkeypatch.setattr(bg, "_run_db_steps", lambda: passes.append("db") or {})
    monkeypatch.setattr(bg, "_db_wake", threading.Event())
    load_meter.listening.set_quiet("08:00")
    try:
        t, _ = _thread(bg._loop)
        assert _until(lambda: bg.status()["current_step"] == "idle")
        assert passes == ["network"] and bg.status()["waiting"] == "Waits for the quiet hours to end at 08:00"
        load_meter.listening.set_quiet(None)
        assert _until(lambda: passes == ["network", "network", "text", "db"])
        assert daily == ["host", "desk"] * 2             # what is due once a day is looked at in each pass
        assert _until(lambda: bg.status()["current_step"] == "idle") and bg.status()["waiting"] is None
    finally:
        load_meter.listening.set_quiet(None)
        bg.stop()
        t.join(WAIT)
    assert not t.is_alive()


@pytest.fixture
def passes(bg, monkeypatch):
    """The loop's three halves stood in for, each pass's said in order; the
    network steps' one seam is the loop's own (_seam)."""
    from routers import host as host_router
    ran = []
    monkeypatch.setattr(host_router, "check_if_due", lambda: None)
    monkeypatch.setattr(bg, "_NETWORK_STEPS", (
        ("lyrics", lambda limit: ran.append("network") or {"processed": 0}, 50, "found", False, ()),))
    monkeypatch.setattr(bg, "_run_local_model_steps", lambda: ran.append("text") or ({}, False))
    monkeypatch.setattr(bg, "_run_db_steps", lambda: ran.append("db") or {})
    monkeypatch.setattr(bg, "_db_wake", threading.Event())
    return ran


def _after_the_music(seconds: float) -> None:
    load_meter.listening.set_tail(seconds)
    load_meter.listening.set(True)
    load_meter.listening.set(False)


def test_in_the_wait_after_the_music_a_pass_leaves_the_text_half_and_the_waits_end_runs_it(
        bg, passes):
    """B-417 (LISTEN-YIELD-2): on a CPU node the model passes begin a while
    after the music stops — a short pause loads no model. The network and
    DB steps run; the line says until when; the loop's idle wait ends at the
    wait's end, which no one else says, and that pass runs the text half."""
    _after_the_music(0.6)
    t, _ = _thread(bg._loop)
    try:
        assert _until(lambda: bg.status()["current_step"] == "idle")
        assert passes == ["network", "db"]
        assert bg.status()["waiting"].startswith("Waits 0 min after HQPlayer stopped · resumes at ")
        assert _until(lambda: passes == ["network", "db", "network", "text"])
        assert _until(lambda: bg.status()["current_step"] == "idle") and bg.status()["waiting"] is None
    finally:
        bg.stop()
        t.join(WAIT)


def test_a_wait_after_the_music_that_ends_during_the_db_steps_runs_the_text_half_at_once(
        bg, passes, monkeypatch):
    """The DB steps take minutes on a Pi: a wait that ended under them is
    no reason for the text half to wait for the next interval."""
    monkeypatch.setattr(bg, "_run_db_steps", lambda: (passes.append("db"), time.sleep(0.5), {})[2])
    _after_the_music(0.2)
    t, _ = _thread(bg._loop)
    try:
        assert _until(lambda: passes == ["network", "db", "network", "text"])
        assert _until(lambda: bg.status()["current_step"] == "idle") and bg.status()["waiting"] is None
    finally:
        bg.stop()
        t.join(WAIT)


def test_the_text_halfs_stop_reads_the_wait_after_the_music_and_the_other_steps_do_not(bg):
    _after_the_music(3600)
    assert bg._model_cancel() and not bg._seam() and not bg._heavy_seam()
    assert bg._forward_stop()
    load_meter.listening.set_tail(0)
    assert not bg._model_cancel() and not bg._forward_stop()


def test_a_heavy_pass_waiting_for_the_lane_takes_it_at_the_text_halfs_seam_never_inside_a_forward(
        bg, monkeypatch):
    """A stream's analysis every few minutes would otherwise cut every bio
    batch of a CPU node before its end: the lane is given at the seam."""
    import device
    monkeypatch.setattr(device, "heavy_pass_wanted", lambda: True)
    assert bg._model_cancel() and not bg._forward_stop()


def test_a_play_in_the_wait_says_the_musics_line_and_a_change_of_the_wait_is_read_at_once(
        bg, passes):
    _after_the_music(3600)
    t, _ = _thread(bg._loop)
    try:
        assert _until(lambda: bg.status()["current_step"] == "idle")
        assert "60 min" in bg.status()["waiting"]
        load_meter.listening.set(True)              # the person plays again: a pass, held
        assert _until(lambda: bg.status()["waiting"] == load_meter.LISTENING_WAIT)
        load_meter.listening.set(False)             # a new wait, said again
        assert _until(lambda: bg.status()["current_step"] == "idle" and "60 min" in (
            bg.status()["waiting"] or ""))
        assert "text" not in passes
        load_meter.listening.set_tail(0)            # the person sets it Off
        assert _until(lambda: "text" in passes)
        assert _until(lambda: bg.status()["current_step"] == "idle") and bg.status()["waiting"] is None
    finally:
        bg.stop()
        t.join(WAIT)


def test_the_canon_step_waits_before_it_takes_the_canon_s_lock(bg, monkeypatch):
    import canon
    from routers import settings as settings_router
    entered = []

    @contextmanager
    def algo_canon(stop=None):
        entered.append(time.monotonic())
        yield True

    monkeypatch.setattr(canon, "algo_canon", algo_canon)
    monkeypatch.setattr(settings_router, "mb_load_active", lambda: False)
    monkeypatch.setattr(bg, "_step_canonize", lambda n: {})
    monkeypatch.setattr(bg, "_step_sync_discographies", lambda n: {})
    monkeypatch.setattr(bg, "_step_backfill_name_latin", lambda n: {})
    monkeypatch.setattr(bg, "_step_lastfm_cap", lambda: {})
    load_meter.listening.set(True)
    t, _ = _thread(bg._run_db_steps)
    assert _until(lambda: bg.status()["waiting"] == load_meter.LISTENING_WAIT)
    assert entered == []
    stopped = _stop_after(0.1)
    t.join(WAIT)
    assert entered and entered[0] >= stopped[0]


def test_a_stop_ends_a_seam_s_wait_for_the_music(bg):
    load_meter.listening.set(True)
    t, out = _thread(bg._seam)
    assert _until(lambda: bg.status()["waiting"] == load_meter.LISTENING_WAIT)
    bg.stop()
    t.join(WAIT)
    assert out == [True] and load_meter.listening.active


def test_the_interval_is_one_wait_that_a_stop_ends(bg, monkeypatch):
    class _Counted(threading.Event):
        def __init__(self):
            super().__init__()
            self.timeouts = []

        def wait(self, timeout=None):
            self.timeouts.append(timeout)
            return super().wait(timeout)

    wake = _Counted()
    monkeypatch.setattr(bg, "_pass_wake", wake)
    t, _ = _thread(bg._sleep_until, 1800)
    assert _until(lambda: wake.timeouts)
    bg.stop()
    t.join(WAIT)
    assert not t.is_alive() and wake.timeouts == [1800]


# ── the canon trigger worker, the scan queue ───────────────────────────────

@pytest.fixture
def main_module(monkeypatch):
    monkeypatch.chdir(BACKEND)   # main mounts static/ relative to the server's directory
    import main
    saved = dict(main._scan_state)
    wanted = {k: (set(v) if isinstance(v, set) else v) for k, v in main._canon_wanted.items()}
    yield main
    main._scan_state.clear()
    main._scan_state.update(saved)
    main._canon_wanted.clear()
    main._canon_wanted.update(wanted)


def test_a_canon_run_waits_while_hqplayer_plays_here_and_takes_what_was_asked_meanwhile(main_module,
                                                                                        monkeypatch):
    runs = []
    monkeypatch.setattr(main_module, "_canon_run",
                        lambda full, owned, phantom, residue: runs.append((time.monotonic(), full, owned)))
    load_meter.listening.set(True)
    main_module._start_canon_trigger(owned=["artist-a"])
    main_module._start_canon_trigger(owned=["artist-b"])
    time.sleep(0.2)
    assert runs == []
    stopped = _stop_after(0.05)
    assert _until(lambda: runs and not main_module._canon_trigger_running)
    assert len(runs) == 1 and runs[0][0] >= stopped[0]
    assert runs[0][1:] == (False, ["artist-a", "artist-b"])


@pytest.fixture
def scans(main_module, monkeypatch):
    from canon import post_import
    from routers import settings as settings_router
    rounds = []
    monkeypatch.setattr(main_module, "_scan_round",
                        lambda req, burst: rounds.append((time.monotonic(), dict(req))) or {})
    monkeypatch.setattr(post_import, "run", lambda *a, **kw: None)
    monkeypatch.setattr(settings_router, "notify_library_subscribers", lambda: None)
    monkeypatch.setattr(main_module, "_scan_pending", None)
    monkeypatch.setattr(main_module, "_scan_canon_owed", None)
    return rounds


def test_the_watcher_s_scan_waits_for_the_stop_and_says_so(main_module, scans):
    """The worker leaves the round waiting — nothing running keeps a
    person's Cancel, Away or Forget waiting — and the music's stop starts it
    (main's subscription to the switch: resume_scans)."""
    load_meter.listening.subscribe(lambda active: active or main_module.resume_scans())
    load_meter.listening.set(True)
    before = main_module._scan_thread
    assert main_module.request_scan({"/music/new": True}, explicit=False) is True
    assert main_module._scan_thread is before     # no worker started for nothing
    assert scans == [] and main_module._scan_state["running"] is False
    assert main_module._scan_state["progress"] == load_meter.LISTENING_WAIT
    assert main_module._scan_pending is not None
    stopped = time.monotonic()
    load_meter.listening.set(False)
    main_module._scan_thread.join(WAIT)
    assert len(scans) == 1 and scans[0][0] >= stopped
    assert main_module._scan_state["running"] is False and main_module._scan_pending is None


def test_a_persons_scan_runs_while_hqplayer_plays_here_and_takes_the_waiting_one_along(main_module,
                                                                                       scans):
    load_meter.listening.set(True)
    main_module.request_scan({"/music/new": True}, explicit=False)
    assert scans == []
    main_module.request_scan({"/music/other": True}, by_person=True)
    main_module._scan_thread.join(WAIT)
    assert len(scans) == 1 and scans[0][1]["by_person"] and len(scans[0][1]["scopes"]) == 2
    assert load_meter.listening.active


def test_a_bursts_canon_begun_before_the_play_is_owed_to_the_stop(main_module, monkeypatch):
    """A watcher's round found new files, then HQPlayer started: the canon
    after the burst runs at the stop, not under the music."""
    from canon import post_import
    from routers import settings as settings_router
    canon = []

    def round_(req, burst):
        load_meter.listening.set(True)        # the play begins during the round
        return {"added": 1}

    monkeypatch.setattr(main_module, "_scan_round", round_)
    monkeypatch.setattr(post_import, "run", lambda *a, **kw: canon.append(time.monotonic()))
    monkeypatch.setattr(settings_router, "notify_library_subscribers", lambda: None)
    monkeypatch.setattr(main_module, "_scan_pending", None)
    monkeypatch.setattr(main_module, "_scan_canon_owed", None)
    load_meter.listening.subscribe(lambda active: active or main_module.resume_scans())
    main_module.request_scan({"/music/new": True}, explicit=False)
    main_module._scan_thread.join(WAIT)
    assert canon == [] and main_module._scan_canon_owed is not None
    stopped = time.monotonic()
    load_meter.listening.set(False)
    main_module._scan_thread.join(WAIT)
    assert len(canon) == 1 and canon[0] >= stopped and main_module._scan_canon_owed is None


# ── the scrobble canon, the notary, the Home ranking ───────────────────────

class _ThreadEnds(BaseException):
    """Ends a consumer thread the test started (it catches Exception)."""


def test_the_scrobble_canon_waits_before_its_pass_lock(monkeypatch):
    from canon import scrobbles
    wake, passes = threading.Event(), []
    monkeypatch.setattr(scrobbles, "_wake_event", wake)
    monkeypatch.setattr(scrobbles, "_take_scope", lambda: object())

    def run_pass(scope):
        passes.append(time.monotonic())
        raise _ThreadEnds()

    monkeypatch.setattr(scrobbles, "run_pass", run_pass)
    load_meter.listening.set(True)
    def consume():
        try:
            scrobbles._consume()
        except _ThreadEnds:
            pass

    t = threading.Thread(target=consume, daemon=True)
    t.start()
    wake.set()
    time.sleep(0.2)
    assert passes == []
    assert scrobbles._pass_lock.acquire(timeout=WAIT)     # an import session is never kept waiting
    scrobbles._pass_lock.release()
    stopped = _stop_after(0.05)
    t.join(WAIT)
    assert passes and passes[0] >= stopped[0]


def test_the_notary_waits_and_signs_once_for_what_woke_it_meanwhile(monkeypatch):
    import notary
    n = notary._Notary()
    signed = []
    monkeypatch.setattr(n, "_sign", lambda reasons: signed.append((time.monotonic(), list(reasons))))
    monkeypatch.setattr(n, "_stamp_if_due", lambda: None)
    monkeypatch.setattr(n, "_next_attempt", lambda: None)
    load_meter.listening.set(True)
    t = n._thread = threading.Thread(target=n._loop, daemon=True)
    t.start()
    n.wake("sonic pass")
    n.wake("background pass")
    time.sleep(0.2)
    assert signed == []
    stopped = _stop_after(0.05)
    assert _until(lambda: signed)
    n.stop()
    t.join(WAIT)
    assert len(signed) == 1 and signed[0][0] >= stopped[0]
    assert signed[0][1] == ["sonic pass", "background pass"]


def test_a_notary_waiting_for_the_music_stops_at_once(monkeypatch):
    import notary
    n = notary._Notary()
    monkeypatch.setattr(n, "_sign", lambda reasons: pytest.fail("signed while it stopped"))
    monkeypatch.setattr(n, "_next_attempt", lambda: None)
    monkeypatch.setattr(n, "_drop_conn", lambda: None)
    load_meter.listening.set(True)
    n._thread = threading.Thread(target=n._loop, daemon=True)
    n._thread.start()
    n.wake("sonic pass")
    time.sleep(0.1)
    n.stop()
    assert not n._thread.is_alive()


def test_the_home_ranking_is_rebuilt_once_at_the_stop(monkeypatch):
    from routers import home
    rebuilt = []
    monkeypatch.setattr(home._ranking, "rebuild", lambda: rebuilt.append(time.monotonic()))
    load_meter.listening.set(True)
    t, _ = _thread(home._listens_written, [])
    time.sleep(0.2)
    assert rebuilt == []
    stopped = _stop_after(0.05)
    t.join(WAIT)
    assert len(rebuilt) == 1 and rebuilt[0] >= stopped[0]


# ── a dump job, a stream's analysis ────────────────────────────────────────

def test_a_dump_job_waits_before_it_begins_and_says_so(monkeypatch):
    import dump_job
    loads = []
    loader = types.ModuleType("_listen_yield_loader")
    loader.disk_budget, loader.cut_short = lambda: {"can_fit": True}, lambda: False
    loader.download_and_load = lambda progress, force, hold: loads.append(time.monotonic()) or {}
    monkeypatch.setitem(sys.modules, "_listen_yield_loader", loader)
    said = []
    job = dump_job.DumpJob("test", "_listen_yield_loader", "test", read=lambda k: None,
                           write=lambda k, v: None, notify=lambda: said.append(job.state["progress"]))
    load_meter.listening.set(True)
    t, _ = _thread(job.run, False)
    assert _until(lambda: load_meter.LISTENING_WAIT in said)
    assert loads == [] and not job.load_active()      # queued: the scan and the canon go on
    stopped = _stop_after(0.05)
    t.join(WAIT)
    assert loads and loads[0] >= stopped[0] and job.state["running"] is False


# ── MusicBrainz's answers, gear research ───────────────────────────────────

def test_musicbrainz_s_queue_asks_its_own_next_question_at_the_stop(monkeypatch):
    import api_cooldown
    import mb_answers
    from desktop.p2p.mb_asks import PRIORITY_PERSON
    asked = []
    monkeypatch.setattr(mb_answers, "required", lambda: True)
    monkeypatch.setattr(api_cooldown, "cooling_down", lambda source: None)
    monkeypatch.setattr(mb_answers, "db_query_one", lambda sql, params=None: {
        "kind": "artist", "mbid": "m-own", "author": "", "priority": PRIORITY_PERSON + 1})
    worker = mb_answers._Worker()

    def one(kind, mbid, author):
        asked.append(time.monotonic())
        raise _ThreadEnds()

    monkeypatch.setattr(worker, "_one", one)
    load_meter.listening.set(True)

    def run():
        try:
            worker._run()
        except _ThreadEnds:
            pass

    t = threading.Thread(target=run, daemon=True)
    t.start()
    time.sleep(0.2)
    assert asked == []
    stopped = _stop_after(0.05)
    t.join(WAIT)
    assert asked and asked[0] >= stopped[0]


def test_a_persons_question_is_asked_of_musicbrainz_while_hqplayer_plays_here(monkeypatch):
    """Discovery's mint, the assistant's resolve, the album page's Buy check
    wait on an answer: a person's question at the head of the queue goes
    at once; the node's own waits — and a person's arriving meanwhile ends
    that wait."""
    import api_cooldown
    import mb_answers
    from desktop.p2p.mb_asks import PRIORITY_PERSON
    heads = [{"kind": "artist", "mbid": "m-own", "author": "", "priority": PRIORITY_PERSON + 1}]
    asked = []
    monkeypatch.setattr(mb_answers, "required", lambda: True)
    monkeypatch.setattr(api_cooldown, "cooling_down", lambda source: None)
    monkeypatch.setattr(mb_answers, "db_query_one", lambda sql, params=None: heads[-1])
    worker = mb_answers._Worker()

    def one(kind, mbid, author):
        asked.append(mbid)
        raise _ThreadEnds()

    monkeypatch.setattr(worker, "_one", one)
    load_meter.listening.set(True)

    def run():
        try:
            worker._run()
        except _ThreadEnds:
            pass

    t = threading.Thread(target=run, daemon=True)
    t.start()
    time.sleep(0.2)
    assert asked == []                       # the node's own question waits
    heads.append({"kind": "artist", "mbid": "m-person", "author": "", "priority": PRIORITY_PERSON})
    worker.wake()                            # enqueue's wake, or the NOTIFY's
    t.join(WAIT)
    assert asked == ["m-person"] and load_meter.listening.active


def test_gear_research_claims_its_next_row_at_the_stop_and_its_stop_ends_the_wait(monkeypatch):
    import gear_research_worker as gear
    claimed = []
    monkeypatch.setattr(gear, "_worker_running", True)
    monkeypatch.setattr(gear, "nobody_researches", lambda: False)
    monkeypatch.setattr(gear, "waits_for_claude", lambda look=True: False)

    def claim():
        claimed.append(time.monotonic())
        gear._worker_running = False
        return None

    monkeypatch.setattr(gear, "_claim_next", claim)
    monkeypatch.setattr(gear, "_claim_next_pair", lambda: None)
    load_meter.listening.set(True)
    t, _ = _thread(gear._drain_queue)
    time.sleep(0.2)
    assert claimed == []
    stopped = _stop_after(0.05)
    t.join(WAIT)
    assert claimed and claimed[0] >= stopped[0]
    # Its stop ends a wait for the music
    monkeypatch.setattr(gear, "_worker_running", True)
    load_meter.listening.set(True)
    t, _ = _thread(gear._drain_queue)
    time.sleep(0.1)
    gear._worker_running = False
    load_meter.listening.interrupt()
    t.join(WAIT)
    assert not t.is_alive() and len(claimed) == 1


def test_the_wakes_that_come_while_a_timed_stamp_waits_for_the_music_are_signed(monkeypatch):
    import notary
    n = notary._Notary()
    signed, stamps = [], []
    monkeypatch.setattr(n, "_sign", lambda reasons: signed.append(list(reasons)))
    monkeypatch.setattr(n, "_stamp_if_due", lambda: stamps.append(1))
    due = [time.time()]                       # the stamp's deadline: now
    monkeypatch.setattr(n, "_next_attempt", lambda: due.pop() if due else None)
    load_meter.listening.set(True)
    t = n._thread = threading.Thread(target=n._loop, daemon=True)
    t.start()
    assert _until(lambda: load_meter.listening._cond._waiters)   # the timed wake, held
    n.wake("background pass")
    load_meter.listening.set(False)
    assert _until(lambda: signed)
    n.stop()
    t.join(WAIT)
    assert signed == [["background pass"]] and stamps


def test_a_watcher_event_during_a_listen_leaves_a_removals_outcome_on_the_screen(main_module, scans):
    """Away, Forget or a Rescan's yes ended with its outcome (its plan's id,
    its words): a watcher event while HQPlayer plays queues its round and
    wipes nothing, nor does the removal's own resume_scans."""
    outcome = {"plan_id": 7, "removed": 3}
    main_module._scan_state.update(running=False, result=outcome,
                                   progress="Forgotten — 3 file(s) removed")
    load_meter.listening.set(True)
    main_module.request_scan({"/music/new": True}, explicit=False)
    main_module.resume_scans()
    assert main_module._scan_state["result"] == outcome and main_module._scan_state["running"] is False
    assert scans == []


def test_a_cancelled_burst_owes_no_canon_to_the_stop(main_module, monkeypatch):
    from canon import post_import
    from routers import settings as settings_router
    canon = []

    def round_(req, burst):
        main_module._scan_state["cancel_requested"] = True    # the person's Cancel
        main_module._scan_state["progress"] = "Scan cancelled"
        load_meter.listening.set(True)
        return {"added": 1}

    monkeypatch.setattr(main_module, "_scan_round", round_)
    monkeypatch.setattr(post_import, "run", lambda *a, **kw: canon.append(1))
    monkeypatch.setattr(settings_router, "notify_library_subscribers", lambda: None)
    monkeypatch.setattr(main_module, "_scan_pending", None)
    monkeypatch.setattr(main_module, "_scan_canon_owed", None)
    main_module.request_scan({"/music/new": True}, explicit=False)
    main_module._scan_thread.join(WAIT)
    assert main_module._scan_canon_owed is None and canon == []
    assert main_module._scan_state["progress"] == "Scan cancelled"
