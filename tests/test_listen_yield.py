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
- The scan queue holds the watcher's and the start's rounds; a person's
  Scan runs.
- A dump job holds before it begins, a stream's analysis before its GPU
  work, with no more than two streams' bytes kept meanwhile.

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
    bg.told = told
    return bg


def test_a_network_step_waits_at_its_seam_says_so_and_goes_on_at_the_stop(bg, monkeypatch):
    ran = []
    monkeypatch.setattr(bg, "_NETWORK_STEPS", (
        ("lyrics", lambda limit: ran.append(time.monotonic()) or {"processed": 0}, 50, "found", False, ()),))
    load_meter.listening.set(True)
    t, _ = _thread(bg._run_network_steps)
    assert _until(lambda: bg.status()["waiting"] == "listening")
    assert ran == [] and bg.told
    stopped = _stop_after(0.1)
    t.join(WAIT)
    assert ran and ran[0] >= stopped[0] and bg.status()["waiting"] is None


def test_the_canon_step_waits_before_it_takes_the_canon_s_lock(bg, monkeypatch):
    import canon
    from routers import settings as settings_router
    entered = []

    @contextmanager
    def algo_canon():
        entered.append(time.monotonic())
        yield True

    monkeypatch.setattr(canon, "algo_canon", algo_canon)
    monkeypatch.setattr(settings_router, "mb_load_active", lambda: False)
    monkeypatch.setattr(bg, "_step_canonize", lambda n: {})
    monkeypatch.setattr(bg, "_step_sync_discographies", lambda n: {})
    monkeypatch.setattr(bg, "_step_backfill_name_latin", lambda n: {})
    load_meter.listening.set(True)
    t, _ = _thread(bg._run_db_steps)
    assert _until(lambda: bg.status()["waiting"] == "listening")
    assert entered == []
    stopped = _stop_after(0.1)
    t.join(WAIT)
    assert entered and entered[0] >= stopped[0]


def test_a_stop_ends_a_seam_s_wait_for_the_music(bg):
    load_meter.listening.set(True)
    t, out = _thread(bg._seam)
    assert _until(lambda: bg.status()["waiting"] == "listening")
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
                        lambda full, owned, phantom: runs.append((time.monotonic(), full, owned)))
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
    return rounds


def test_the_watcher_s_scan_waits_while_hqplayer_plays_here_and_says_so(main_module, scans):
    load_meter.listening.set(True)
    main_module.request_scan({"/music/new": True}, explicit=False)
    assert _until(lambda: main_module._scan_state["progress"] == load_meter.LISTENING_WAIT)
    assert scans == []
    stopped = _stop_after(0.1)
    main_module._scan_thread.join(WAIT)
    assert len(scans) == 1 and scans[0][0] >= stopped[0]
    assert main_module._scan_state["running"] is False
    assert main_module._scan_state["progress"] != load_meter.LISTENING_WAIT


def test_a_persons_scan_runs_while_hqplayer_plays_here_and_takes_the_waiting_one_along(main_module,
                                                                                       scans):
    load_meter.listening.set(True)
    main_module.request_scan({"/music/new": True}, explicit=False)
    assert _until(lambda: main_module._scan_state["progress"] == load_meter.LISTENING_WAIT)
    main_module.request_scan({"/music/other": True}, by_person=True)
    main_module._scan_thread.join(WAIT)
    assert not main_module._scan_thread.is_alive()
    assert len(scans) == 1 and scans[0][1]["by_person"] and len(scans[0][1]["scopes"]) == 2
    assert load_meter.listening.active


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
    monkeypatch.setattr(n, "_sign", lambda reasons, full: signed.append((time.monotonic(), list(reasons))))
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
    monkeypatch.setattr(n, "_sign", lambda reasons, full: pytest.fail("signed while it stopped"))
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
    loader.disk_budget = lambda: {"can_fit": True}
    loader.download_and_load = lambda progress, force: loads.append(time.monotonic()) or {}
    monkeypatch.setitem(sys.modules, "_listen_yield_loader", loader)
    said = []
    job = dump_job.DumpJob("test", "_listen_yield_loader", "test", read=lambda k: None,
                           write=lambda k, v: None, notify=lambda: said.append(job.state["progress"]))
    load_meter.listening.set(True)
    t, _ = _thread(job.run, False)
    assert _until(lambda: load_meter.LISTENING_WAIT in said)
    assert loads == []
    stopped = _stop_after(0.05)
    t.join(WAIT)
    assert loads and loads[0] >= stopped[0] and job.state["running"] is False


@pytest.fixture
def enricher(monkeypatch):
    import hardware_profile
    import provenance
    from streaming import enrichment
    monkeypatch.setattr(hardware_profile, "resolve", lambda: types.SimpleNamespace(
        stream_enrich_mode="full", unload_instruments_after_run=False))
    monkeypatch.setattr(provenance, "fingerprinter", lambda: types.SimpleNamespace(ok=True))
    e = enrichment.PreviewEnricher()
    yield e
    e.stop()


def test_a_stream_s_analysis_waits_while_hqplayer_plays_here_keeping_two_streams_at_most(enricher,
                                                                                         monkeypatch):
    enriched = []
    monkeypatch.setattr(enricher, "_enrich", lambda track_id, *a: enriched.append((time.monotonic(), track_id)))
    load_meter.listening.set(True)
    for n in range(4):
        enricher.submit(f"track-{n}", b"fLaC", (200.0,), True, "demo")
    time.sleep(0.2)
    assert enriched == [] and len(enricher._inflight) == 2
    stopped = _stop_after(0.05)
    assert _until(lambda: len(enriched) == 2)
    assert [t for _, t in enriched] == ["track-0", "track-1"]
    assert all(at >= stopped[0] for at, _ in enriched)


# ── MusicBrainz's answers, gear research ───────────────────────────────────

def test_musicbrainz_s_queue_asks_its_next_question_at_the_stop(monkeypatch):
    import api_cooldown
    import mb_answers
    asked = []
    monkeypatch.setattr(mb_answers, "required", lambda: True)
    monkeypatch.setattr(api_cooldown, "cooling_down", lambda source: None)

    def next_row(sql, params):
        asked.append(time.monotonic())
        raise _ThreadEnds()

    monkeypatch.setattr(mb_answers, "db_query_one", next_row)
    worker = mb_answers._Worker()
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


def test_gear_research_claims_its_next_row_at_the_stop_and_its_stop_ends_the_wait(monkeypatch):
    import gear_research_worker as gear
    claimed = []
    monkeypatch.setattr(gear, "_worker_running", True)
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
