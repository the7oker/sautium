"""One heavy model pass on the accelerator at a time (backend/device.py
heavy_pass) and the passes that take it: the analysis run's audio and text
halves, the background text half, a stream's analysis and its lyrics, and the
idle release of the stream analyser's instrument pair. On 2026-10-25 a 24 GB
Mac's backend held 32 GiB of Metal memory after one text pass alone; passes
that each size their work to the whole device must not share it. The passes
wait their turn in the order they asked, the run gives way at its batch seams,
and a stopping node tells whatever waits. The models are fakes; the lane, the
loop, the run and the stream's jobs are the real ones."""

import concurrent.futures
import logging
import shutil
import sys
import threading
import time
import types
import uuid
from pathlib import Path

import numpy as np
import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import device  # noqa: E402

WAIT = 10   # seconds that bound every wait of these tests

AUDIO = "the analysis run's audio half"
TEXT = "the analysis run's text half"


@pytest.fixture(autouse=True)
def lane(monkeypatch):
    """A lane of the test's own; the allocator's cache is counted, never
    asked of torch: the pass that held the accelerator at each return of it."""
    monkeypatch.setattr(device, "_lane", device._Lane())
    freed = []
    monkeypatch.setattr(device, "empty_cache", lambda dev=None: freed.append(_holder()))
    return freed


def _holder():
    return device._lane.holder


def _waiting():
    return len(device._lane.queue)


def _until(cond):
    deadline = time.monotonic() + WAIT
    while not cond():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.005)


class Pass(threading.Thread):
    """A heavy pass in a thread of its own: in the accelerator until `finish`,
    or out at once when it was not let in."""

    def __init__(self, label):
        super().__init__(daemon=True)
        self.label, self.held = label, None
        self.inside, self.end = threading.Event(), threading.Event()

    def run(self):
        with device.heavy_pass(self.label) as held:
            self.held = held
            self.inside.set()
            if held:
                assert self.end.wait(WAIT)

    def begin(self):
        self.start()
        assert self.inside.wait(WAIT)
        return self

    def finish(self):
        self.end.set()
        self.join(WAIT)
        assert not self.is_alive()


def test_a_background_thread_takes_the_share_as_it_is_now_at_each_model_pass(monkeypatch):
    """B-302 (a): a supply read weak, or a dip, after a background thread
    began narrows the share from its next model pass (the lane's entry) —
    the thread and the pool its work made earlier (torch's OpenMP team keeps
    the CPUs it was made on: review round 1, L4, measured), every thread on
    the old share, another share thread's among them, whose batch then reads
    the share it runs on (round 2, M-a); a thread that is no background's —
    a person's search, on every CPU — is never moved."""
    import hardware_profile
    from desktop import machine_tier
    affinity = {}                                  # tid → its CPUs; the process (getpid) on all four
    moved = []
    me = lambda: threading.get_native_id()         # noqa: E731

    def setaff(tid, cpus):
        affinity[tid] = set(cpus)
        moved.append((tid, sorted(cpus)))
    monkeypatch.setattr(hardware_profile.os, "sched_setaffinity", setaff)
    monkeypatch.setattr(hardware_profile.os, "sched_getaffinity",
                        lambda tid: set(affinity.get(me() if tid == 0 else tid, {0, 1, 2, 3})))
    monkeypatch.setattr(machine_tier, "usable_cores", lambda *a: 4)
    monkeypatch.setattr(hardware_profile, "resolve",
                        lambda: types.SimpleNamespace(models_on_cpu=True, cores=4, name="lite"))
    POOL, PERSON = 901, 902
    monkeypatch.setattr(hardware_profile, "_tasks", lambda: [POOL, PERSON, *affinity])
    affinity[POOL] = {2, 3}                         # the team the background's first region made
    seen = {}
    other_began, other_go, other_done = threading.Event(), threading.Event(), threading.Event()

    def other():
        """A second share thread (the streaming preview's): moved by the
        first's reshare while its batch runs."""
        affinity[me()] = {2, 3}
        hardware_profile._share_threads.inside = True
        seen["other_began"] = hardware_profile.thread_share()
        other_began.set()
        other_go.wait(WAIT)
        seen["other_ended"] = hardware_profile.thread_share()        # its batch: recorded under neither
        calls = len(moved)
        with device.heavy_pass("loop"):
            seen["other_pass"] = moved[calls:]                          # already moved: no call of its own
        other_done.set()

    def background():
        affinity[me()] = {2, 3}
        hardware_profile._share_threads.inside = True          # what into_the_share left
        with device.heavy_pass("loop") as held:
            seen["before"] = (held, list(moved))
        began = hardware_profile.thread_share()
        hardware_profile.note_supply_read(3000)
        seen["batch"] = (began, hardware_profile.thread_share(), hardware_profile.share_width())
        with device.heavy_pass("loop") as held:
            seen["weak"] = (held, sorted(t for t, cpus in moved if cpus == [3]) == sorted([me(), POOL, side.native_id]),
                            sorted(affinity[PERSON]) if PERSON in affinity else "untouched")
        other_go.set()
        other_done.wait(WAIT)
        moved.clear()
        with device.heavy_pass("loop"):
            seen["again"] = list(moved)                          # no change: no call
        hardware_profile.note_supply_read(5000)
        with device.heavy_pass("loop"):
            seen["widened"] = (sorted(affinity[me()]), sorted(affinity[POOL]), sorted(affinity[side.native_id]))

    def person():
        with device.heavy_pass("search"):
            seen["person"] = PERSON not in affinity
        seen["person_share"] = hardware_profile.thread_share()      # no share of its own: the machine's

    side = threading.Thread(target=other)
    side.start()
    other_began.wait(WAIT)
    for target in (background, person):
        t = threading.Thread(target=target)
        t.start()
        t.join()
    side.join(WAIT)
    assert seen == {"other_began": 2, "before": (True, []), "batch": (2, 2, 1), "weak": (True, True, "untouched"),
                    "other_ended": 1, "other_pass": [], "again": [], "widened": ([2, 3], [2, 3], [2, 3]),
                    "person": True, "person_share": 2}


def test_a_run_holding_the_lane_takes_the_share_again_at_each_batch_seam(lane, monkeypatch):
    """Review round 3 (H1): an analysis run holds the lane for its whole
    audio half — hours on a Pi — and steps aside only at its batch seams. A
    dip or a weak read under way narrows it from its next batch: the seam
    takes the share as it is now, whether others waited or not; a thread
    that holds nothing takes nothing."""
    import hardware_profile
    calls = []
    monkeypatch.setattr(hardware_profile, "reshare", lambda: calls.append(threading.get_native_id()))
    seen = {}

    def run():
        with device.heavy_pass("the analysis run's audio half") as held:
            seen["entry"] = (held, len(calls))
            seen["seam"] = (device.give_way(), len(calls))
            seen["stepped"] = (device.step_out(lambda: None), len(calls))

    t = threading.Thread(target=run)
    t.start()
    t.join(WAIT)
    seen["elsewhere"] = (device.give_way(), len(calls))
    assert seen == {"entry": (True, 1), "seam": (True, 2), "stepped": (True, 3), "elsewhere": (True, 3)}


def test_a_share_thread_a_changed_cpuset_moved_goes_back_alone(monkeypatch):
    """Review round 3 (M1): `docker update --cpuset-cpus` under way moves a
    share thread off its share onto the process's CPUs (the kernel's
    fallback) — where every other thread of the process is: that one thread
    goes back to the share, nothing else moves."""
    import hardware_profile
    from desktop import machine_tier
    moved = []
    monkeypatch.setattr(hardware_profile.os, "sched_getaffinity", lambda tid: {0, 1})
    monkeypatch.setattr(hardware_profile.os, "sched_setaffinity", lambda tid, cpus: moved.append((tid, list(cpus))))
    monkeypatch.setattr(machine_tier, "usable_cores", lambda *a: 2)
    monkeypatch.setattr(hardware_profile, "resolve",
                        lambda: types.SimpleNamespace(models_on_cpu=True, cores=2, name="lite"))
    monkeypatch.setattr(hardware_profile, "_tasks", lambda: [901, 902])

    def background():
        hardware_profile._share_threads.inside = True
        hardware_profile.reshare()
    t = threading.Thread(target=background)
    t.start()
    t.join(WAIT)
    assert moved == [(0, [1])]


def test_a_pass_waits_until_the_one_that_holds_the_accelerator_has_ended(lane):
    first = Pass("first").begin()
    second = Pass("second")
    second.start()
    _until(device.heavy_pass_wanted)
    assert not second.inside.is_set()
    first.finish()
    assert second.inside.wait(WAIT)
    # the first one gave its cache back while the accelerator was still its own
    assert lane == ["first"]
    second.finish()
    assert lane == ["first", "second"] and _holder() is None


def test_the_passes_that_wait_go_in_the_order_they_asked():
    holder = Pass("holder").begin()
    first, second = Pass("first"), Pass("second")
    first.start()
    _until(lambda: _waiting() == 1)
    second.start()
    _until(lambda: _waiting() == 2)
    holder.finish()
    assert first.inside.wait(WAIT) and not second.inside.is_set()
    first.finish()
    assert second.inside.wait(WAIT)
    second.finish()


def test_a_pass_that_does_not_wait_is_turned_away_while_one_holds_the_accelerator(lane):
    holder = Pass("holder").begin()
    with device.heavy_pass("eager", wait=False) as held:
        assert held is False
    # nothing given back for a pass that never held it, and the holder keeps it
    assert lane == [] and _holder() == "holder"
    holder.finish()
    with device.heavy_pass("eager", wait=False) as held:
        assert held is True


def test_a_pass_that_waits_comes_before_one_that_does_not():
    # the moment between a pass's end and the start of the one that waited for it
    device._lane.queue.append(object())
    with device.heavy_pass("eager", wait=False) as held:
        assert held is False
    assert _holder() is None


def test_the_end_of_a_pass_that_failed_gives_back_and_frees_the_accelerator(lane):
    with pytest.raises(RuntimeError):
        with device.heavy_pass("failing"):
            raise RuntimeError("a failed batch")
    assert lane == ["failing"] and _holder() is None
    with device.heavy_pass("next", wait=False) as held:
        assert held is True


def test_a_thread_that_holds_the_accelerator_cannot_take_it_again():
    with device.heavy_pass("outer"):
        with pytest.raises(RuntimeError, match="holds the accelerator already"):
            with device.heavy_pass("inner"):
                pass
        assert _holder() == "outer"
    assert _holder() is None


def test_what_waits_for_an_idle_accelerator_runs_at_once_when_it_is():
    calls = []
    device.call_when_idle(lambda: calls.append("now"))
    assert calls == ["now"]


def test_what_waits_for_an_idle_accelerator_runs_once_after_the_last_pass():
    calls = []

    def note():
        calls.append(threading.current_thread().name)

    first = Pass("first").begin()
    second = Pass("second")
    second.start()
    _until(device.heavy_pass_wanted)
    device.call_when_idle(note)
    device.call_when_idle(note)         # asked again meanwhile
    first.finish()
    assert second.inside.wait(WAIT)
    assert calls == []                  # the pass that waited went first
    second.finish()
    assert calls == [second.name]       # once, at the end of the last pass, in its thread


def test_a_standing_subscriber_hears_every_fall_to_idle_until_its_subscription_ends():
    calls = []
    off = device.on_idle(lambda: calls.append(threading.current_thread().name))
    assert device.idle() and calls == []
    first = Pass("first").begin()
    second = Pass("second")
    second.start()
    _until(device.heavy_pass_wanted)
    assert not device.idle()
    first.finish()
    assert second.inside.wait(WAIT)
    assert calls == []                  # a pass waited: not idle yet
    second.finish()
    assert calls == [second.name] and device.idle()
    with device.heavy_pass("third"):
        assert not device.idle()
    assert len(calls) == 2              # again, where call_when_idle is told once
    off()
    with device.heavy_pass("fourth"):
        pass
    assert len(calls) == 2


def test_a_subscriber_that_fails_is_said_and_keeps_neither_the_pass_nor_the_others(caplog):
    caplog.set_level(logging.ERROR, logger="device")
    calls = []

    def fails():
        raise ValueError("a subscriber's own failure")

    with device.heavy_pass("a pass"):
        device.call_when_idle(fails)
        device.call_when_idle(lambda: calls.append("idle"))
    assert calls == ["idle"] and _holder() is None
    said = [r for r in caplog.records if r.name == "device"]
    assert len(said) == 1 and said[0].exc_info


def test_a_pass_with_nothing_waiting_gives_nothing_at_its_seam(lane):
    with device.heavy_pass("long"):
        assert device.give_way() is True
        assert lane == [] and _holder() == "long"


def test_a_long_pass_gives_way_at_its_seam_and_holds_the_accelerator_again(lane):
    events, idle = [], []
    short = Pass("short")

    def long_pass():
        with device.heavy_pass("long"):
            short.start()
            _until(device.heavy_pass_wanted)
            device.call_when_idle(lambda: idle.append("idle"))
            events.append(("gave way", device.give_way()))
            events.append(("holds again", _holder()))

    long = threading.Thread(target=long_pass, daemon=True)
    long.start()
    assert short.inside.wait(WAIT)      # the waiting pass went at the seam
    assert lane == ["long"]             # given back first
    assert idle == []
    short.finish()
    long.join(WAIT)
    assert events == [("gave way", True), ("holds again", "long")]
    # idle only once the long one ended, not while it waited its turn again
    assert lane == ["long", "short", "long"] and idle == ["idle"]


def test_a_pass_that_waits_its_turn_is_told_before_and_after_and_keeps_its_place(lane):
    """MODELS-RUN-1: `on_wait` around a wait for the turn runs outside the
    lane's lock, and the waiter keeps the place it asked for."""
    said = []
    first = Pass("first").begin()

    def second():
        with device.heavy_pass("second", on_wait=lambda w: said.append(("second", w,
                                                                          _holder()))):
            said.append(("second inside", _holder()))
    waiter = threading.Thread(target=second, daemon=True)
    waiter.start()
    _until(lambda: said)
    third = Pass("third")
    third.start()
    _until(lambda: _waiting() == 2)
    first.finish()
    waiter.join(WAIT)
    assert said == [("second", True, "first"), ("second", False, "second"),
                    ("second inside", "second")]
    assert third.inside.wait(WAIT)                  # after the second, as asked
    third.finish()


def test_a_waiter_whose_own_stop_is_set_leaves_the_queue(lane):
    first = Pass("first").begin()
    stopped, inside = [], []

    def waiter():
        with device.heavy_pass("a stream's analysis", stop=lambda: bool(stopped)) as held:
            inside.append(held)
    t = threading.Thread(target=waiter, daemon=True)
    t.start()
    _until(device.heavy_pass_wanted)
    stopped.append(True)
    device.interrupt_waits()
    t.join(WAIT)
    assert inside == [False] and not device.heavy_pass_wanted() and _holder() == "first"
    first.finish()


def test_a_stopped_enrichers_job_waiting_for_its_turn_leaves_the_queue(stream):
    """Round 2's M1: a stream job queued behind a person's run (which keeps
    the lane through a listening) leaves at the enricher's stop — the streaming
    library switched off — and the spool keeps its stream."""
    analysis = Pass(AUDIO).begin()
    stream.submit()
    _until(device.heavy_pass_wanted)
    stream.enricher.stop()
    _until(lambda: stream.enricher._jobs == {})
    assert not device.heavy_pass_wanted() and stream.seen == []
    assert sorted(p.suffix for p in stream.spool.iterdir()) == [".audio", ".json"]
    analysis.finish()


def test_a_stream_job_whose_turn_comes_while_the_music_plays_leaves_the_lane(stream, lane):
    """Round 3: a job never waits for the music holding the lane — the run
    behind it would wait the listening out in its give-way. Its turn is left
    at once and asked for again at the stop."""
    from desktop.p2p import load_meter
    analysis = Pass(AUDIO).begin()
    stream.submit()
    _until(device.heavy_pass_wanted)
    load_meter.listening.set(True)                  # the music starts while it waits its turn
    try:
        analysis.finish()
        _until(lambda: _holder() is None and not device.heavy_pass_wanted())
        assert stream.seen == [] and stream.enricher._hold is None
        assert lane == [AUDIO, "a stream's analysis"]      # its turn, left at once
    finally:
        load_meter.listening.set(False)
    _until(lambda: stream.enricher._jobs == {})
    assert stream.seen == [("features", "a stream's analysis"),
                           ("segments", "a stream's analysis")]


def test_a_stopping_node_tells_the_waiting_and_lets_none_begin(lane):
    calls = []
    holder = Pass("holder").begin()
    waiting = Pass("waiting")
    waiting.start()
    _until(device.heavy_pass_wanted)
    device.call_when_idle(lambda: calls.append("idle"))
    device.close_heavy_passes()
    assert waiting.inside.wait(WAIT) and waiting.held is False
    waiting.join(WAIT)
    for wait in (True, False):
        with device.heavy_pass("late", wait=wait) as held:
            assert held is False
    assert device.heavy_pass_wanted()            # a pass that yields stops
    device.call_when_idle(lambda: calls.append("after the stop"))
    holder.finish()
    assert _holder() is None and calls == [] and lane == ["holder"]


def test_a_pass_that_gives_way_while_the_node_stops_ends_holding_nothing():
    events = []
    short = Pass("short")

    def long_pass():
        with device.heavy_pass("long"):
            short.start()
            _until(device.heavy_pass_wanted)
            events.append(device.give_way())
            events.append(device.give_way())

    long = threading.Thread(target=long_pass, daemon=True)
    long.start()
    assert short.inside.wait(WAIT)
    device.close_heavy_passes()
    long.join(WAIT)
    assert not long.is_alive() and events == [False, False]
    # the long one's end left the short one's hold alone
    assert _holder() == "short"
    short.finish()
    assert _holder() is None


# ── the background text half ───────────────────────────────────────────────

@pytest.fixture
def loop(monkeypatch):
    import background_enrichment as loop
    import hardware_profile
    monkeypatch.setattr(hardware_profile, "resolve",
                        lambda: types.SimpleNamespace(ml_available=True, name="full"))
    monkeypatch.setattr(loop, "_pass_wake", threading.Event())
    monkeypatch.setattr(loop, "_state", {**loop._state, "cancel": False,
                                         "total": dict(loop._state["total"])})
    return loop


def test_the_background_text_half_gives_way_to_a_busy_accelerator_and_follows_it(loop,
                                                                                  monkeypatch):
    ran = []
    monkeypatch.setattr(loop, "_LOCAL_MODEL_STEPS", (
        ("text_emb", lambda limit: ran.append(_holder()) or {"processed": 0}, 500),))
    run = Pass(AUDIO).begin()
    assert loop._run_local_model_steps() == ({"text_half": {"held": "accelerator"}}, False)
    assert ran == [] and not loop._pass_wake.is_set()
    run.finish()
    assert loop._pass_wake.is_set()     # woken by the run's end, not by the interval
    loop._run_local_model_steps()
    assert ran == ["the background text half"]


def test_a_pass_that_asks_for_the_accelerator_stops_the_text_half_at_its_next_batch(loop,
                                                                                    monkeypatch):
    run = Pass(AUDIO)
    asked = []

    def text_step(limit):
        run.start()                     # the run is asked for mid-step
        _until(device.heavy_pass_wanted)
        asked.append(loop._model_cancel())    # what a generator asks before each batch
        return {"processed": 1, "success": 1}

    later = []
    monkeypatch.setattr(loop, "_LOCAL_MODEL_STEPS", (
        ("text_emb", text_step, 500),
        ("lyrics_emb", lambda limit: later.append(limit) or {"processed": 0}, 200)))
    loop._run_local_model_steps()
    assert asked == [True] and later == []    # it stopped, and the next step did not begin
    assert run.inside.wait(WAIT)              # the run went in at the half's end
    assert not loop._pass_wake.is_set()
    run.finish()
    assert loop._pass_wake.is_set()


# ── the analysis run ───────────────────────────────────────────────────────

@pytest.fixture
def run(monkeypatch):
    """run_parallel_enrichment with every model step a fake that says which
    pass held the accelerator when it ran; `steps` says what each step does."""
    import audio_analysis
    import embeddings
    import enrichment_embeddings
    import hardware_profile
    import instrument_tagger
    import lyrics_embeddings
    import notary
    import text_embeddings
    import track_enrichment
    from canon import migrations

    seen = []
    steps = {}

    def step(what):
        def call(**kw):
            seen.append((what, _holder()))
            return steps.get(what, lambda cancel: {"success": 1})(kw.get("cancel_flag"))
        return call

    from routers import settings as settings_router
    monkeypatch.setattr(hardware_profile, "resolve", lambda: types.SimpleNamespace(
        ml_available=True, unload_instruments_after_run=True))
    monkeypatch.setattr(settings_router, "instruments_on", lambda: True)
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(migrations, "normalize_artists", lambda db, pass1: {})
    monkeypatch.setattr(notary, "wake", lambda *a, **kw: None)
    monkeypatch.setattr(embeddings, "newest_file_id", lambda db: 0)
    monkeypatch.setattr(embeddings, "sonic_work_since", lambda *a: False)
    monkeypatch.setattr(embeddings, "AudioEmbeddingGenerator", lambda: types.SimpleNamespace(
        sonic_pass=step("sonic")))
    monkeypatch.setattr(audio_analysis, "AudioAnalyzer", lambda: types.SimpleNamespace(
        instrument_pass=step("instruments")))
    monkeypatch.setattr(instrument_tagger, "release_instrument_tagger",
                        lambda dev: seen.append(("AST+PaSST released", _holder())))
    monkeypatch.setattr(text_embeddings, "generate_text_embeddings", step("titles"))
    monkeypatch.setattr(lyrics_embeddings, "generate_lyrics_embeddings", step("lyrics"))
    monkeypatch.setattr(enrichment_embeddings, "generate_all_enrichment_embeddings",
                        step("bios and genres"))
    return types.SimpleNamespace(
        go=lambda cancel=None, progress=None: track_enrichment.run_parallel_enrichment(
            skip_lyrics=True, cancel_flag=cancel, progress_cb=progress),
        seen=seen, steps=steps)


def test_the_analysis_run_holds_the_accelerator_for_each_of_its_halves(run, lane):
    run.go()
    assert run.seen == [("sonic", AUDIO), ("instruments", AUDIO), ("AST+PaSST released", AUDIO),
                        ("titles", TEXT), ("lyrics", TEXT), ("bios and genres", TEXT)]
    assert lane == [AUDIO, TEXT] and _holder() is None


def _batches(events, n, after_first=None):
    """A generator's batches, each asked of its cancel flag first."""
    def generate(cancel):
        for b in range(1, n + 1):
            if cancel():
                break
            events.append(f"batch {b}")
            if b == 1 and after_first:
                after_first()
        return {"success": 1}
    return generate


def test_a_streams_analysis_waits_one_batch_of_the_run_not_the_run(run):
    events = []

    def stream():
        with device.heavy_pass("a stream's analysis") as held:
            events.append(("stream", held, _holder()))

    job = threading.Thread(target=stream, daemon=True)

    def asked_mid_run():
        job.start()
        _until(device.heavy_pass_wanted)

    run.steps["sonic"] = _batches(events, 3, after_first=asked_mid_run)
    run.go()
    job.join(WAIT)
    assert events == ["batch 1", ("stream", True, "a stream's analysis"), "batch 2", "batch 3"]


def test_a_run_leaves_the_accelerator_for_the_quiet_hours_and_a_streams_analysis_takes_it(run):
    """QUIET-PI-1 Q2: a stream's analysis is not held by the hours. The run
    under way when they begin waits for their end outside the lane — the
    stream's analysis takes it meanwhile — and asks for its turn again at
    the end."""
    from desktop.p2p import load_meter
    events = []

    def stream():
        with device.heavy_pass("a stream's analysis") as held:
            events.append(("stream", held, _holder()))

    run.steps["sonic"] = _batches(events, 3, after_first=lambda: load_meter.listening.set_quiet("08:00"))
    go = threading.Thread(target=run.go, daemon=True)
    try:
        go.start()
        _until(lambda: events == ["batch 1"] and _holder() is None)
        job = threading.Thread(target=stream, daemon=True)
        job.start()
        job.join(WAIT)
        assert events == ["batch 1", ("stream", True, "a stream's analysis")] and _holder() is None
        load_meter.listening.set_quiet(None)
        go.join(WAIT)
    finally:
        load_meter.listening.set_quiet(None)
    assert events == ["batch 1", ("stream", True, "a stream's analysis"), "batch 2", "batch 3"]


def test_a_pass_steps_out_for_a_wait_and_asks_its_turn_again_behind_the_one_that_came(lane):
    second = Pass("second")
    back = []

    def run():
        with device.heavy_pass("the run") as held:
            assert held
            back.append(device.step_out(second.begin))
            back.append(_holder())

    t = threading.Thread(target=run, daemon=True)
    t.start()
    _until(second.inside.is_set)
    assert second.held and _holder() == "second" and back == []
    second.finish()
    t.join(WAIT)
    assert back == [True, "the run"] and _holder() is None
    assert lane == ["the run", "second", "the run"]         # each leave gives back


def test_a_stopping_node_ends_the_run_at_its_next_batch(run):
    """Its seam gave the accelerator up: no stage after it begins, and the
    instrument pair, which a stream's analysis let in at that seam may be
    using, is not the run's to release."""
    events = []
    run.steps["sonic"] = _batches(events, 3, after_first=device.close_heavy_passes)
    run.go()
    assert events == ["batch 1"]
    assert run.seen == [("sonic", AUDIO)]


def test_a_cancelled_run_ends_at_its_next_batch_and_gives_the_pair_back(run):
    """Cancelled, the run still holds the accelerator: its seam gives no way
    to the stream's analysis that waits, no stage after it begins, and the
    pair goes inside the audio half, before that analysis is let in."""
    events, cancelled = [], []

    def stream():
        with device.heavy_pass("a stream's analysis"):
            run.seen.append(("a stream's analysis", _holder()))

    job = threading.Thread(target=stream, daemon=True)

    def cancelled_with_a_stream_waiting():
        cancelled.append(True)
        job.start()
        _until(device.heavy_pass_wanted)

    run.steps["sonic"] = _batches(events, 3, after_first=cancelled_with_a_stream_waiting)
    run.go(cancel=lambda: bool(cancelled))
    job.join(WAIT)
    assert events == ["batch 1"]
    assert run.seen == [("sonic", AUDIO), ("AST+PaSST released", AUDIO),
                        ("a stream's analysis", "a stream's analysis")]


def test_what_runs_at_once_for_an_idle_accelerator_is_guarded_as_the_rest(caplog):
    caplog.set_level(logging.ERROR, logger="device")

    def fails():
        raise ValueError("a callback's own failure")

    device.call_when_idle(fails)        # no pass holds it: at once, nothing raised here
    assert [r.exc_info is not None for r in caplog.records if r.name == "device"] == [True]


def test_a_cache_that_fails_to_return_keeps_neither_the_lane_nor_the_callbacks(monkeypatch,
                                                                             caplog):
    caplog.set_level(logging.ERROR, logger="device")

    def fails(dev=None):
        raise RuntimeError("the allocator's own failure")

    monkeypatch.setattr(device, "empty_cache", fails)
    calls = []
    with device.heavy_pass("a pass"):
        device.call_when_idle(lambda: calls.append("idle"))
    assert calls == ["idle"] and _holder() is None
    assert len([r for r in caplog.records if r.name == "device"]) == 1


# ── a stream's analysis and its lyrics ─────────────────────────────────────

@pytest.fixture
def stream_db(scratch_dsn, monkeypatch):
    import database
    from sqlalchemy.orm import sessionmaker
    engine = database.make_engine(scratch_dsn)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine))
    yield engine
    engine.dispose()


@pytest.fixture
def stream(stream_db, monkeypatch, tmp_path):
    """A stream's analysis with every model a fake that says which pass held
    the accelerator when it ran, its audio a minute of silence, its track in
    the catalogue."""
    import analysis_pace
    import librosa
    import provenance
    from sqlalchemy import text
    from streaming import enrichment
    monkeypatch.setattr(analysis_pace, "available_memory_gb", lambda: 64.0)   # any track fits

    seen = []

    from routers import settings as settings_router

    class Models:
        ensemble = None

        def features_from_array(self, audio, sr):
            seen.append(("features", _holder()))

        def _compute_segments(self, audio):
            seen.append(("segments", _holder()))

        def _get_or_create_embedding_model(self, db):
            return None

    monkeypatch.setattr(librosa, "load",
                        lambda f, sr, mono: (np.zeros(48000 * 60, dtype=np.float32), sr))
    monkeypatch.setattr(settings_router, "instruments_on", lambda: False)
    monkeypatch.setattr(provenance, "create_stream_source", lambda *a: 1)
    monkeypatch.setattr(provenance, "held_in_group", lambda *a, **kw: False)
    track = str(uuid.uuid4())
    with stream_db.begin() as conn:
        conn.execute(text("INSERT INTO tracks (id, title) VALUES (:id, 'demo-track')"),
                     {"id": track})
    _a_passing_fingerprinter(monkeypatch)
    enricher = enrichment.PreviewEnricher(tmp_path)
    monkeypatch.setattr(enricher, "_models", lambda sonic, tag: (Models(), Models()))
    yield types.SimpleNamespace(
        enricher=enricher, seen=seen, spool=tmp_path,
        submit=lambda: enricher.submit(track, b"stream", (60.0,), True, "youtube"))
    enricher.stop()


def test_a_streams_analysis_waits_for_the_accelerator_and_works_inside_it(stream, lane):
    """The whole job is the accelerator's turn: nothing of it — not even its
    decode — runs while another pass holds it."""
    analysis = Pass(AUDIO).begin()
    stream.submit()
    _until(device.heavy_pass_wanted)
    assert stream.seen == []            # it waits: the track may never stream in full again
    assert sorted(p.suffix for p in stream.spool.iterdir()) == [".audio", ".json"]
    analysis.finish()
    _until(lambda: stream.enricher._jobs == {})
    assert stream.seen == [("features", "a stream's analysis"),
                           ("segments", "a stream's analysis")]
    assert lane == [AUDIO, "a stream's analysis"]
    assert list(stream.spool.iterdir()) == []


def test_a_streams_analysis_waiting_when_the_node_stops_ends_without_it(stream):
    analysis = Pass(AUDIO).begin()
    stream.submit()
    _until(device.heavy_pass_wanted)
    device.close_heavy_passes()
    _until(lambda: stream.enricher._jobs == {})
    assert stream.seen == []
    # its analysis did not begin: the spool keeps the stream for the next start
    assert sorted(p.suffix for p in stream.spool.iterdir()) == [".audio", ".json"]
    analysis.finish()


def _a_passing_fingerprinter(monkeypatch):
    import provenance
    monkeypatch.setattr(provenance, "fingerprinter",
                        lambda: provenance.Fingerprinter("ok", "/usr/bin/fpcalc"))


def _written(enricher):
    """What was handed to the spool's writer is written."""
    enricher._writer.submit(lambda: None).result(WAIT)


def test_a_stopped_enricher_takes_no_job_and_keeps_the_queued_in_the_spool(monkeypatch, tmp_path):
    from streaming import enrichment
    _a_passing_fingerprinter(monkeypatch)
    enricher = enrichment.PreviewEnricher(tmp_path)
    began, release = [], threading.Event()

    def enrich(track_id, *a):
        began.append(track_id)
        assert release.wait(WAIT)
        return True

    monkeypatch.setattr(enricher, "_enrich", enrich)
    under_way, queued, after = (str(uuid.uuid4()) for _ in range(3))
    enricher.submit(under_way, b"stream", (60.0,), True, "youtube")
    _until(lambda: began == [under_way])
    enricher.submit(queued, b"stream", (60.0,), True, "youtube")
    _written(enricher)
    enricher.stop()
    enricher.submit(after, b"stream", (60.0,), True, "youtube")
    release.set()
    enricher._pool.shutdown(wait=True)
    assert began == [under_way]
    # the cancelled job's end is said too: the queue drains and its models' hold ends
    assert enricher._jobs == {} and enricher._hold is None
    # the queued stream waits in the spool for the next start; the one analysed went
    assert sorted(p.name for p in tmp_path.iterdir()) == [f"{queued}.audio", f"{queued}.json"]


def test_a_streams_job_is_handed_to_its_workers_under_the_lock_its_stop_takes(monkeypatch,
                                                                               tmp_path):
    """A stop between the check and the hand-over would have the pool refuse
    the write into the media proxy's hook, or the job into the writer."""
    from streaming import enrichment
    handed = []
    _a_passing_fingerprinter(monkeypatch)
    enricher = enrichment.PreviewEnricher(tmp_path)
    _written(enricher)
    track = str(uuid.uuid4())
    writer = enricher._writer
    monkeypatch.setattr(enricher, "_writer", types.SimpleNamespace(
        submit=lambda fn, *a: handed.append(("write", enricher._lock.locked())) or writer.submit(
            fn, *a)))
    monkeypatch.setattr(enricher, "_pool", types.SimpleNamespace(
        submit=lambda *a: handed.append(("job", enricher._lock.locked()))))
    enricher.submit(track, b"stream", (60.0,), True, "youtube")
    writer.submit(lambda: None).result(WAIT)
    lyrics = enrichment.PreviewLyricsEnricher()
    monkeypatch.setattr(lyrics, "_fetcher", types.SimpleNamespace(
        submit=lambda *a: handed.append(("lyrics", lyrics._lock.locked()))))
    lyrics.submit(types.SimpleNamespace(track_id=uuid.uuid4(), title="a title", artist="an artist",
                                        album=None, duration=None))
    assert handed == [("write", True), ("job", True), ("lyrics", True)]
    # no hold is taken at a submit: the job takes it after the music's wait
    assert enricher._hold is None and lyrics._hold is None
    enricher._jobs.clear()              # the jobs no pool runs
    lyrics._jobs.clear()
    monkeypatch.undo()
    enricher.stop()
    lyrics.stop()


def test_a_streams_analyser_keeps_no_model_of_its_own(monkeypatch, tmp_path):
    """Each use reads the process-wide pair: one the run released is taken
    anew, loaded again if so."""
    import instrument_tagger
    from streaming import enrichment
    monkeypatch.setattr(instrument_tagger, "get_instrument_tagger",
                        lambda dev: f"the pair as it is now on {dev}")
    enricher = enrichment.PreviewEnricher(tmp_path)
    _, analyzer = enricher._models(sonic=False, tag=True)
    assert analyzer.ensemble == f"the pair as it is now on {analyzer.device}"
    assert "ensemble" not in vars(analyzer)
    enricher.stop()


@pytest.fixture
def released(monkeypatch):
    """The models kept, the instrument pair in memory; who released it."""
    import instrument_tagger
    import model_cache
    seen = []
    monkeypatch.setattr(model_cache, "_kept", True)
    monkeypatch.setitem(instrument_tagger._cache, "cpu", object())
    monkeypatch.setattr(instrument_tagger, "release_instrument_tagger",
                        lambda dev: seen.append(_holder()))
    return seen


@pytest.fixture
def an_enricher(tmp_path):
    from streaming import enrichment
    made = []
    yield lambda: made.append(enrichment.PreviewEnricher(tmp_path)) or made[-1]
    for enricher in made:
        enricher.stop()


def test_the_drains_release_of_the_instrument_pair_comes_after_the_accelerators_passes(
        released, an_enricher):
    enricher = an_enricher()
    analysis = Pass(AUDIO).begin()       # the run tags with the same pair
    enricher._idle_release()
    assert released == []
    analysis.finish()
    assert released == ["the preview's idle release"]


def test_a_release_that_waited_leaves_the_pair_to_a_job_that_came_meanwhile(released,
                                                                            an_enricher):
    enricher = an_enricher()
    analysis = Pass(AUDIO).begin()
    enricher._idle_release()
    enricher._jobs["a track streamed meanwhile"] = concurrent.futures.Future()
    analysis.finish()
    assert released == []


def test_the_queues_drain_releases_the_pair_where_the_profile_wants_it_back(released, monkeypatch,
                                                                           an_enricher):
    """No timer: the drain is the work's end, and only the profiles that want
    the pair back release it."""
    enricher = an_enricher()
    monkeypatch.setattr(enricher, "_analyse", lambda track_id: True)
    for wants_it_back, expected in ((False, []), (True, ["the preview's idle release"])):
        enricher._idle_unload = wants_it_back
        enricher._jobs["t1"] = concurrent.futures.Future()
        enricher._run("t1")
        assert released == expected and enricher._hold is None


def test_while_the_models_are_given_back_the_drain_leaves_the_pair_to_the_residency(
        released, monkeypatch, an_enricher):
    import model_cache
    monkeypatch.setattr(model_cache, "_kept", False)
    an_enricher()._idle_release()
    assert released == []


def test_an_idle_release_with_nothing_loaded_asks_nothing_of_torch(monkeypatch, an_enricher):
    """A torch-less node runs no analysis, but its queue drains after every
    stream all the same."""
    import model_cache
    monkeypatch.setattr(model_cache, "_kept", True)
    enricher = an_enricher()
    monkeypatch.setitem(sys.modules, "device", None)     # no torch: no device module
    monkeypatch.delitem(sys.modules, "instrument_tagger", raising=False)
    enricher._idle_release()


def test_a_streams_lyrics_are_embedded_as_a_heavy_pass(stream_db, monkeypatch, lane):
    import lyrics_embeddings
    from sqlalchemy import text
    from streaming import enrichment
    track = uuid.uuid4()
    with stream_db.begin() as conn:
        conn.execute(text("INSERT INTO tracks (id, title) VALUES (:id, 'demo-track')"), {"id": track})
        conn.execute(text("INSERT INTO track_lyrics (track_id, source, plain_lyrics) "
                          "VALUES (:id, 'lrclib', 'A synthetic line.')"), {"id": track})
    seen = []
    monkeypatch.setattr(lyrics_embeddings, "generate_lyrics_embeddings",
                        lambda track_ids: seen.append((track_ids, _holder())))
    import hardware_profile
    monkeypatch.setattr(hardware_profile, "resolve",
                        lambda: types.SimpleNamespace(ml_available=True))
    lyrics = enrichment.PreviewLyricsEnricher()
    assert lyrics._fetch(str(track), "demo-track", "demo-artist", None, None)   # held: no fetch
    lyrics._embed_lyrics(str(track))
    assert seen == [([track], "a stream's lyrics")]
    assert lane == ["a stream's lyrics"]
    device.close_heavy_passes()
    lyrics._embed_lyrics(str(track))
    assert len(seen) == 1                # the node stops: not embedded
    lyrics._end_hold()                   # the queue's drain, which no worker said here
    lyrics.stop()


# ── HQPlayer plays on this machine (LISTEN-YIELD-1) ─────────────────────────

def test_the_analysis_run_waits_at_its_seam_while_hqplayer_plays_here(run):
    """The first batch's commit done, HQPlayer starts: the next batch begins
    only at its stop — the run waits, it does not end."""
    from desktop.p2p import load_meter
    events, stopped = [], []

    def music_starts():
        load_meter.listening.set(True)

        def stop():
            time.sleep(0.3)
            stopped.append(time.monotonic())
            load_meter.listening.set(False)
        threading.Thread(target=stop, daemon=True).start()

    def sonic(cancel):
        for b in range(1, 3):
            if cancel():
                break
            events.append((f"batch {b}", time.monotonic()))
            if b == 1:
                music_starts()
        return {"success": 1}

    run.steps["sonic"] = sonic
    run.go()
    assert [e for e, _ in events] == ["batch 1", "batch 2"]
    assert stopped and events[1][1] >= stopped[0]
    assert ("instruments", AUDIO) in run.seen


def test_a_streamed_tracks_lyrics_are_fetched_while_it_plays_and_embedded_after_the_stop(
        stream_db, monkeypatch, lane):
    """B-236 O1: the fetch is network and metadata — the assistant's
    get_lyrics reads it while the stream still plays (LISTEN-YIELD-1: the
    assistant never waits) — so it runs at once, the next track's too; only
    the embed waits for the music's stop, holding no model and no turn on
    the accelerator meanwhile."""
    import hardware_profile
    import lrclib
    import lyrics_embeddings
    import model_cache
    from desktop.p2p import load_meter
    from sqlalchemy import text
    from streaming import enrichment
    monkeypatch.setattr(hardware_profile, "resolve",
                        lambda: types.SimpleNamespace(ml_available=True))
    tracks = [uuid.uuid4(), uuid.uuid4()]
    with stream_db.begin() as conn:
        for t in tracks:
            conn.execute(text("INSERT INTO tracks (id, title) VALUES (:id, 'demo-track')"),
                         {"id": t})
    fetched = []

    class Lrclib:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def fetch_and_store(self, db, track_id, **_kw):
            db.execute(text("INSERT INTO track_lyrics (track_id, source, plain_lyrics) "
                            "VALUES (:id, 'lrclib', 'A synthetic line.')"), {"id": track_id})
            db.commit()
            fetched.append((track_id, load_meter.listening.active))
            return {"status": "plain"}

    monkeypatch.setattr(lrclib, "LrclibService", Lrclib)
    embedded = []
    monkeypatch.setattr(lyrics_embeddings, "generate_lyrics_embeddings",
                        lambda track_ids: embedded.append((track_ids, _holder())))
    lyrics = enrichment.PreviewLyricsEnricher()
    load_meter.listening.set(True)
    try:
        for t in tracks:
            lyrics.submit(types.SimpleNamespace(track_id=t, title="demo-track",
                                                artist="demo-artist", album=None, duration=60.0))
        _until(lambda: len(fetched) == 2)
        assert fetched == [(t, True) for t in tracks]      # both, while the music plays
        with stream_db.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM track_lyrics WHERE track_id = ANY(:t)"),
                                {"t": tracks}).scalar() == 2
        time.sleep(0.2)
        assert embedded == [] and lane == [] and _holder() is None
        assert lyrics._hold is None and "a stream's lyrics" not in model_cache.holders("text")
        assert set(lyrics._jobs) == {str(t) for t in tracks}   # the embeds wait their turn
    finally:
        load_meter.listening.set(False)
    _until(lambda: lyrics._jobs == {})
    assert embedded == [([t], "a stream's lyrics") for t in tracks]
    _until(lambda: lyrics._hold is None)
    lyrics.stop()


def test_a_stopped_lyrics_enricher_ends_its_fetches_and_its_embeds(stream_db, monkeypatch):
    """A stop cancels the fetches not begun and the embeds waiting for the
    music, each one's end said: its queue drains, no model held."""
    import hardware_profile
    from desktop.p2p import load_meter
    from streaming import enrichment
    monkeypatch.setattr(hardware_profile, "resolve",
                        lambda: types.SimpleNamespace(ml_available=True))
    lyrics = enrichment.PreviewLyricsEnricher()
    began, release = threading.Event(), threading.Event()
    embedded = []
    first, second, third = (str(uuid.uuid4()) for _ in range(3))

    def fetch(track_id, *a):
        if track_id == second:
            began.set()
            assert release.wait(WAIT)
        return True
    monkeypatch.setattr(lyrics, "_fetch", fetch)
    import lyrics_embeddings
    monkeypatch.setattr(lyrics_embeddings, "generate_lyrics_embeddings",
                        lambda track_ids: embedded.append(track_ids))
    load_meter.listening.set(True)
    try:
        for t in (first, second, third):
            lyrics.submit(types.SimpleNamespace(track_id=t, title="t", artist="a",
                                                album=None, duration=None))
        assert began.wait(WAIT)     # the first's embed waits for the music
        lyrics.stop()               # the third's fetch had not begun
        release.set()               # the second's ends after the stop: nothing handed on
        _until(lambda: lyrics._jobs == {})
        assert lyrics._hold is None and embedded == []
    finally:
        load_meter.listening.set(False)


# ── a person's run that waits its turn (B-236, MODELS-RUN-1 round 3's L1) ────

def _running(run, cancel=None):
    """The run in a thread of its own; its progress lines in `said`."""
    out = types.SimpleNamespace(said=[], result=None)

    def go():
        out.result = run.go(cancel=cancel, progress=out.said.append)
    out.thread = threading.Thread(target=go, daemon=True)
    out.thread.start()
    return out


@pytest.mark.parametrize("where", ["its first turn", "its turn again after a give-way"])
def test_a_run_waiting_for_its_turn_ends_at_its_stop(run, monkeypatch, where):
    """A pass ahead of a person's run holds the accelerator — a stream's
    analysis, which on a CPU node takes minutes: the run's Stop ends its
    wait at once (as /enrich/cancel asks: the flag, then interrupt_waits),
    not at that pass's end."""
    stopped = threading.Event()
    ahead = Pass("a stream's analysis")
    if where == "its first turn":
        ahead.begin()
    else:
        def asked_mid_run(cancel):
            for b in range(1, 3):
                if cancel():
                    break
                if b == 1:
                    ahead.start()
                    _until(device.heavy_pass_wanted)
            return {"success": 1}
        run.steps["sonic"] = asked_mid_run
    job = _running(run, cancel=stopped.is_set)
    if where == "its first turn":
        _until(device.heavy_pass_wanted)
    else:
        assert ahead.inside.wait(WAIT)              # the run gave way at its seam
        _until(lambda: _waiting() == 1)
    stopped.set()
    device.interrupt_waits()
    job.thread.join(WAIT)
    assert not job.thread.is_alive()                # ended with the pass ahead still at work
    assert _holder() == "a stream's analysis" and _waiting() == 0
    assert ("titles", TEXT) not in run.seen
    ahead.finish()
    if where != "its first turn":
        # the pair it holds no lane to release goes once the lane is idle
        _until(lambda: ("AST+PaSST released", "the analysis run's release of AST+PaSST")
               in run.seen)


def test_the_runs_stop_wakes_a_wait_for_its_turn(monkeypatch):
    """/enrich/cancel wakes what waits in the accelerator's lane, as it wakes
    what waits for the music."""
    monkeypatch.chdir(BACKEND)
    import asyncio
    import main
    woken = []
    monkeypatch.setattr(device, "interrupt_waits", lambda: woken.append(True))
    monkeypatch.setitem(main._enrich_state, "running", True)
    monkeypatch.setitem(main._enrich_state, "cancel_requested", False)
    assert asyncio.run(main.enrich_cancel())["success"]
    assert main._enrich_state["cancel_requested"] and woken == [True]


def test_a_run_asked_while_hqplayer_plays_says_so_and_waits_for_the_stop_outside_the_lane(run):
    """A pass ahead holds the accelerator when HQPlayer starts here and a
    person starts a run: the run says "Waiting while HQPlayer plays" at once
    — not after that pass — and asks for its turn after the stop, so the
    pass behind it is not kept waiting through the listening either."""
    from desktop.p2p import load_meter
    ahead = Pass("a stream's analysis").begin()
    load_meter.listening.set(True)
    try:
        job = _running(run)
        _until(lambda: any(load_meter.LISTENING_WAIT in line for line in job.said))
        assert _holder() == "a stream's analysis" and _waiting() == 0
        ahead.finish()
        time.sleep(0.2)
        assert _holder() is None and run.seen == []     # the music plays: nothing begins
    finally:
        load_meter.listening.set(False)
    job.thread.join(WAIT)
    assert not job.thread.is_alive()
    assert run.seen[0] == ("sonic", AUDIO)
    assert not any(load_meter.LISTENING_WAIT in line for line in job.said[-1:])
