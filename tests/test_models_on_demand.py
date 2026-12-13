"""How long a model stays in memory (MODELS-ON-DEMAND-1, 2026-11-28).

"Models in memory" (`compute.models_kept`): kept — what loads stays — or
loaded when needed: every piece of work that uses a model holds it
(model_cache.held / Hold), and the last hold's end gives it back, in one
residency thread woken by that end (never a timer). What is measured here is
real memory where the runtime allows it: a model of ~256 MiB of torch tensors
is built by the test (the suite has no model files; the real models were
measured by sautium-private tools/lab/models_probe, PROPOSAL §1.2).

- a hold keeps a model; its end gives it back, its memory returned;
- a second hold keeps it until the last ends; a hold taken during a give-back
  finds it gone and loads it again;
- kept, nothing is given back; a change of the choice applies at once;
- a model loaded with no hold on it is given back once loaded;
- a reference the design missed is said as an error;
- the query holds its models from before the SQL's assembly to its rows, and
  `wait` loads them before it answers (real DB);
- the assistant's turns hold what their searches used to the last turn's end;
- the background text half holds BGE-M3 for a drain; the stream enrichers for
  their queue, the idle timer gone;
- a load and a give-back trim the C library's heap.
"""

import gc
import sys
import threading
import time
import types
import uuid
import weakref
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
BACKEND = REPO / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import model_cache  # noqa: E402

MIB = 2 ** 20


@pytest.fixture
def mc(monkeypatch):
    """model_cache with state of the test's own, "when needed"; `mc.changed`
    is set at every change of the models' state."""
    for name, value in (("_cache", {}), ("_load_events", {}), ("_fetches", {}), ("_owed", set()),
                        ("_holds", {m: [] for m in model_cache.MODELS}),
                        ("_kept", False), ("_listeners", [])):
        monkeypatch.setattr(model_cache, name, value)
    changed = threading.Event()
    model_cache.on_change(changed.set)
    model_cache.changed = changed
    yield model_cache
    del model_cache.changed


def _until(predicate, timeout=10.0):
    """The residency thread works in its own time: wait for its change."""
    deadline = time.monotonic() + timeout
    while not predicate():
        left = deadline - time.monotonic()
        if left <= 0:
            return False
        model_cache.changed.wait(min(left, 0.5))
        model_cache.changed.clear()
    return True


def _anonymous_mib() -> int:
    with open("/proc/self/smaps_rollup") as f:
        for line in f:
            if line.startswith("Anonymous:"):
                return int(line.split()[1]) // 1024
    raise AssertionError("no Anonymous line")


class Big:
    """A model of the test's own: ~256 MiB of torch tensors on `device`."""

    def __init__(self, device="cpu"):
        torch = pytest.importorskip("torch")
        self.model = torch.ones(64 * MIB, dtype=torch.float32, device=device)   # 256 MiB, touched


def _load(mc, key, device="cpu"):
    """A wrapper's load whose construction holds the models' lock, as the
    modules' loads do."""
    def build():
        with mc._factory_lock:
            return Big(device)
    return mc.get_model(key, build)


# -- holds and the give-back ---------------------------------------------------------------

@pytest.mark.skipif(not Path("/proc/self/smaps_rollup").exists(), reason="Linux's smaps_rollup")
def test_a_holds_end_gives_the_model_back_and_its_memory_with_it(mc):
    torch = pytest.importorskip("torch")
    torch.ones(1)                                   # torch's own memory before the count
    gc.collect()
    before = _anonymous_mib()
    with mc.held("clap", "a search"):
        alive = weakref.ref(_load(mc, "clap"))
        assert _anonymous_mib() - before >= 200
        assert mc.is_loaded("clap") and mc.resident("clap")
    assert _until(lambda: not mc.resident("clap"))
    gc.collect()
    assert alive() is None
    assert _anonymous_mib() - before < 32


def test_a_second_hold_keeps_the_model_until_the_last_ends(mc):
    first = mc.Hold("text", "a page's search session")
    with mc.held("text", "a search"):
        _load(mc, "enrichment")
    assert mc.holders("text") == ["a page's search session"]
    # nothing owed while one holds it
    assert not _until(lambda: not mc.resident("text"), timeout=0.5)
    first.end()
    first.end()                                     # an end said twice is one end
    assert _until(lambda: not mc.resident("text"))


def test_one_model_behind_two_wrappers_is_given_back_whole(mc):
    with mc.held("text", "a lyrics search"):
        _load(mc, "enrichment")
        _load(mc, "lyrics")
    assert _until(lambda: not mc.is_loaded("enrichment") and not mc.is_loaded("lyrics"))


def test_a_hold_taken_during_a_give_back_finds_the_model_gone_and_loads_it_again(mc, monkeypatch):
    """The give-back runs under _factory_lock: a hold taken once its caches
    are emptied never gets the model it drops — the load waits for it and
    loads one of its own. (A hold taken before the check keeps the model:
    test_a_second_hold_keeps_the_model_until_the_last_ends.)"""
    entered, go = threading.Event(), threading.Event()

    class SlowDevice:
        @staticmethod
        def empty_cache():
            entered.set()
            go.wait(5)
    monkeypatch.setitem(sys.modules, "device", SlowDevice)
    with mc.held("clap", "a search"):
        first = weakref.ref(_load(mc, "clap"))
    assert entered.wait(5)                          # the give-back is under way, the wrapper dropped
    got = []
    with mc.held("clap", "the next search"):
        loader = threading.Thread(target=lambda: got.append(_load(mc, "clap")))
        loader.start()
        loader.join(0.3)
        assert not got                              # the load waits for the give-back
        go.set()
        loader.join(5)
        assert got and mc.is_loaded("clap")         # a model of its own, loaded again
        assert got[0] is not first()
    assert _until(lambda: not mc.resident("clap"))


def test_kept_models_are_never_given_back(mc):
    mc.set_kept(True)
    with mc.held("clap", "a search"):
        alive = weakref.ref(_load(mc, "clap"))
    mc._give_back("clap")                           # asked anyway: refused while kept
    assert mc.is_loaded("clap") and alive() is not None


def test_the_choice_applies_at_once(mc):
    mc.set_kept(True)
    held = mc.Hold("text", "a pass")
    _load(mc, "clap")
    _load(mc, "enrichment")
    mc.set_kept(False)                              # what nothing holds goes now, the held one stays
    assert _until(lambda: not mc.resident("clap"))
    assert mc.is_loaded("enrichment")
    held.end()
    assert _until(lambda: not mc.resident("text"))


def test_a_kicked_load_is_loading_at_once(mc, monkeypatch):
    """A page that reads the state right after its word sees its model
    loading, never "neither" — which it takes for a load that failed."""
    go = threading.Event()
    monkeypatch.setitem(mc.LOADERS, "clap", lambda: (go.wait(5), Big())[1])
    with mc.held("clap", "a page's search session"):
        mc.kick_load("clap")
        assert mc.state() == {"loaded": [], "loading": ["clap"]}
        go.set()
        assert _until(lambda: mc.is_loaded("clap"))
    assert _until(lambda: not mc.resident("clap"))


def test_a_module_another_thread_is_importing_is_waited_for(mc, tmp_path, monkeypatch):
    """model_module hands out a model module only once its body has run."""
    import builtins
    monkeypatch.setattr(builtins, "SLOW_MODULE_STARTED", threading.Event(), raising=False)
    (tmp_path / "slow_model_module.py").write_text(
        "import builtins, time\nbuiltins.SLOW_MODULE_STARTED.set()\ntime.sleep(0.5)\n"
        "_cache = {}\ndef get(): return 'ready'\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    first = threading.Thread(target=lambda: mc.model_module("slow_model_module"))
    first.start()
    assert builtins.SLOW_MODULE_STARTED.wait(5)     # its body runs, its names not made yet
    assert mc.model_module("slow_model_module").get() == "ready"     # not a half-made module
    first.join(5)
    monkeypatch.delitem(sys.modules, "slow_model_module")


def test_a_model_loaded_with_nothing_holding_it_is_given_back_once_loaded(mc):
    """A search's kicked load that outlived its query: nothing waits for it."""
    _load(mc, "translate")
    assert _until(lambda: not mc.resident("translate"))


def test_a_load_holds_its_model_until_its_wrapper_is_in(mc):
    """The factory runs outside the models' lock (B-22): the load's own hold
    keeps a give-back — owed by the module's load inside it — from meeting
    the model before its wrapper is in the cache; its end owes back what
    nothing else holds."""
    during = []

    def build():
        with mc._factory_lock:
            model = Big()
        mc.after_load("clap")                       # a module's load: owed, nothing else holds it
        during.append(mc.holders("clap"))
        return model

    alive = weakref.ref(mc.get_model("clap", build))
    assert during == [["the load of 'clap'"]]
    assert _until(lambda: not mc.resident("clap"))
    gc.collect()
    assert alive() is None


def test_a_reference_the_design_missed_is_said_as_an_error(mc, caplog):
    """The translator's weights are its wrapper's own (no module keeps them)."""
    with mc.held("translate", "a search"):
        kept_by_mistake = _load(mc, "translate")
    with caplog.at_level("ERROR", logger="model_cache"):
        assert _until(lambda: not mc.is_loaded("translate"))
        assert _until(lambda: any("still referenced" in r.message for r in caplog.records))
    assert "MADLAD is still referenced" in caplog.text
    del kept_by_mistake


def test_a_wrapper_still_in_a_searchs_hands_is_no_reference_to_its_weights(mc, weights, caplog):
    """Round 2's L4: the CLAP and BGE-M3 wrappers hold no weights; one a
    search still refers to a moment after its hold ended keeps no memory, and
    is not said as one that does."""
    caplog.set_level("INFO", logger="model_cache")
    with mc.held("clap", "a search"):
        wrapper = mc.get_model("clap", mc.LOADERS["clap"])
    assert _until(lambda: "CLAP given back" in caplog.text or "still referenced" in caplog.text)
    assert "still referenced" not in caplog.text and wrapper is not None


def test_the_modules_weights_are_given_back_and_the_pair_unloaded(mc, monkeypatch):
    """The weights a module keeps (instrument_tagger's cache) go with the
    model's give-back; the pair frees its two models itself."""
    unloaded = []

    class Pair:
        def unload(self):
            unloaded.append(True)
    fake = types.ModuleType("instrument_tagger")
    fake._cache = {"cpu": Pair()}

    def release():
        dropped = list(fake._cache.values())
        fake._cache.clear()
        return dropped
    fake.release = release
    monkeypatch.setitem(sys.modules, "instrument_tagger", fake)
    assert mc.resident("tagger") and mc.resident_names() == ["AST+PaSST"]
    mc.Hold("tagger", "a stream's analysis").end()
    assert _until(lambda: not mc.resident("tagger"))
    assert unloaded == [True] and mc.resident_names() == []


def test_a_load_and_a_give_back_trim_the_heap(mc, monkeypatch):
    trims = []
    monkeypatch.setattr(mc, "_trim", lambda pad: trims.append(pad))
    mc.set_kept(True)
    mc.after_load("clap")                           # a module's load, kept: trimmed all the same
    assert trims == [0]
    mc.set_kept(False)
    with mc.held("clap", "a search"):
        _load(mc, "clap")
    assert _until(lambda: not mc.resident("clap"))
    assert len(trims) >= 2


def test_each_modules_load_trims_the_heap_and_owes_an_unheld_model(mc, monkeypatch):
    """The module loaders themselves (CLAP's, BGE-M3's): a load trims, and a
    model loaded with nothing holding it is given back."""
    clap_model = pytest.importorskip("clap_model")
    text_embedder = pytest.importorskip("text_embedder")
    trims = []
    monkeypatch.setattr(mc, "_trim", lambda pad: trims.append(pad))

    class Loaded:
        dtype = None

        def to(self, device):
            return self

        def eval(self):
            return self
    monkeypatch.setattr(mc, "fetch", lambda name: None)
    monkeypatch.setattr(mc, "from_hub", lambda load, name, **kw: Loaded())
    monkeypatch.setattr(clap_model, "_cache", {})
    monkeypatch.setattr(text_embedder, "_cache", {})
    with mc.held(("clap", "text"), "a pass"):
        clap_model.get_clap_model("laion/clap-htsat-unfused", "cpu")
        text_embedder.get_text_embedder("BAAI/bge-m3", "cpu")
        assert trims == [0, 0]                      # each load trimmed, nothing given back yet
    assert _until(lambda: not mc.resident("clap") and not mc.resident("text"))
    clap_model.get_clap_model("laion/clap-htsat-unfused", "cpu")    # held by nothing: owed back
    assert _until(lambda: not mc.resident("clap"))


def test_the_pass_budget_counts_a_given_back_model_again(mc):
    import analysis_pace
    with mc.held("clap", "a pass"):
        _load(mc, "clap")
        assert analysis_pace.resident("clap")
    assert _until(lambda: not analysis_pace.resident("clap"))


def test_a_model_on_the_card_gives_its_memory_back(mc):
    torch = pytest.importorskip("torch")
    if not torch.cuda.is_available():
        pytest.skip("no CUDA here")
    import device                                    # noqa: F401 — the give-back empties its cache
    torch.zeros(1, device="cuda")
    base = torch.cuda.memory_reserved()
    with mc.held("clap", "a search"):
        _load(mc, "clap", device="cuda")
        assert torch.cuda.memory_allocated() >= 250 * MIB
    assert _until(lambda: not mc.resident("clap"))
    assert torch.cuda.memory_reserved() - base <= 64 * MIB


# -- the assistant's turns ----------------------------------------------------------------

def test_a_search_during_a_turn_holds_its_models_to_the_last_turns_end(mc, monkeypatch):
    chat = pytest.importorskip("routers.chat")
    monkeypatch.setattr(chat, "_active_runs", {})
    monkeypatch.setattr(chat, "_turns_hold", None)
    chat.hold_for_turns({"clap"})                   # no turn in flight: nothing held
    assert mc.holders("clap") == []
    chat._active_runs[1] = object()
    chat._active_runs[2] = object()
    with mc.held("clap", "a search"):
        chat.hold_for_turns({"clap"})
        _load(mc, "clap")
    assert mc.holders("clap") == ["the assistant's turns"]
    chat._turn_ended(1)
    assert mc.is_loaded("clap")                      # a turn still runs
    chat._turn_ended(2)
    assert _until(lambda: not mc.resident("clap"))
    assert chat._turns_hold is None


# -- the background text half's drain -----------------------------------------------------

def test_the_background_text_half_holds_the_encoder_for_its_whole_drain(mc, monkeypatch):
    be = pytest.importorskip("background_enrichment")
    import hardware_profile
    monkeypatch.setattr(be, "_drain_hold", None)
    monkeypatch.setattr(hardware_profile, "resolve", lambda: hardware_profile.HardwareProfile(
        name="lite", source="auto", device="cpu", accel_name=None, accel_memory_gb=4.0,
        ram_gb=4.0, cores=4, models="on"))
    loads = []

    def step(limit):
        if not mc.is_loaded("enrichment"):
            loads.append(True)
        _load(mc, "enrichment")
        return {"success": 1}
    monkeypatch.setattr(be, "_LOCAL_MODEL_STEPS", (("enrich_emb", step, 50),))
    for _ in range(3):                               # three passes of one drain
        be._run_local_model_steps()
    assert loads == [True] and mc.holders("text") == ["the background text half's drain"]
    be._end_the_drain()                              # the first pass that leaves no backlog
    assert _until(lambda: not mc.resident("text"))
    be._end_the_drain()                              # and the loop's stop after it: nothing more


def test_a_drain_held_while_hqplayer_plays_gives_its_encoder_back(mc, monkeypatch):
    """LISTEN-YIELD-1's seam waits as long as the listening: the drain holds
    no model through it, and the next text half takes the encoder again."""
    be = pytest.importorskip("background_enrichment")
    import hardware_profile
    from desktop.p2p import load_meter
    from routers import settings as settings_router
    monkeypatch.setattr(be, "_drain_hold", None)
    monkeypatch.setattr(be, "_state", {**be._state, "running": True, "cancel": False, "waiting": None})
    monkeypatch.setattr(settings_router, "notify_library_subscribers", lambda: None)
    monkeypatch.setattr(hardware_profile, "resolve", lambda: hardware_profile.HardwareProfile(
        name="lite", source="auto", device="cpu", accel_name=None, accel_memory_gb=4.0,
        ram_gb=4.0, cores=4, models="on"))
    monkeypatch.setattr(be, "_LOCAL_MODEL_STEPS", (
        ("enrich_emb", lambda limit: _load(mc, "enrichment") and {"success": 1}, 50),))
    monkeypatch.setattr(be, "_NETWORK_STEPS", (
        ("lyrics", lambda limit: {"processed": 0}, 50, "found", False, ()),))
    be._run_local_model_steps()
    assert mc.holders("text") == ["the background text half's drain"]
    load_meter.listening.set(True)
    try:
        t = threading.Thread(target=be._run_network_steps, daemon=True)
        t.start()
        assert _until(lambda: be.status()["waiting"] == load_meter.LISTENING_WAIT)
        assert _until(lambda: not mc.resident("text")) and be._drain_hold is None
    finally:
        load_meter.listening.set(False)
    t.join(5)
    assert not t.is_alive()
    be._run_local_model_steps()                      # the music stopped: the next text half
    assert mc.holders("text") == ["the background text half's drain"] and mc.resident("text")
    be._end_the_drain()


def test_the_loop_ends_the_drain_at_a_pass_with_no_backlog_in_the_quiet_hours_and_at_its_stop():
    source = (BACKEND / "background_enrichment.py").read_text(encoding="utf-8")
    loop = source[source.index("def _loop()"):source.index("def start()")]
    # The quiet hours' end of it: a pass whose network steps still have a
    # backlog gives the encoder back for the night too (QUIET-PI-1), and for
    # the wait after the music (LISTEN-YIELD-2)
    night = "if held is not None:\n                    _end_the_drain()"
    quiet = loop.index(night)
    assert quiet < loop.index("_run_local_model_steps()")
    tail = loop[quiet + len(night):]
    assert tail.index("if backlog or ") < tail.index("_end_the_drain()")
    assert loop.count("_end_the_drain()") == 3      # the night's, the drain's end, and the loop's finally


# -- the stream enrichers' queues ---------------------------------------------------------

def test_a_streams_analysis_holds_its_models_from_its_turn_to_the_queues_drain(mc, monkeypatch,
                                                                              caplog, tmp_path):
    from streaming import enrichment
    import provenance
    monkeypatch.setattr(provenance, "fingerprinter", lambda: types.SimpleNamespace(ok=True))
    caplog.set_level("INFO", logger="model_cache")         # the give-back's word is info
    enricher = enrichment.PreviewEnricher(tmp_path)
    started, go = threading.Event(), threading.Event()

    def enrich(*args):
        started.set()
        go.wait(5)
        _load(mc, "clap")                            # what the analysis uses; the worker keeps none
        return True
    monkeypatch.setattr(enricher, "_enrich", enrich)
    enricher.submit(str(uuid.uuid4()), b"flac", (180.0,), True, "demo")
    assert started.wait(5)
    assert mc.holders("clap") == ["a stream's analysis"]
    go.set()
    assert _until(lambda: enricher._hold is None and not mc.resident("clap"))
    # the give-back's own word, once it has looked for survivors
    assert _until(lambda: "CLAP given back" in caplog.text or "still referenced" in caplog.text)
    assert "still referenced" not in caplog.text
    enricher.stop()


def test_no_timer_waits_for_a_streams_idle():
    source = (BACKEND / "streaming" / "enrichment.py").read_text(encoding="utf-8")
    assert "threading.Timer" not in source and "_IDLE_UNLOAD_SECONDS" not in source


def test_a_streams_lyrics_hold_the_encoder_from_their_turn_to_their_queues_drain(mc, monkeypatch):
    from streaming import enrichment
    enricher = enrichment.PreviewLyricsEnricher()
    go = threading.Event()

    def embed(*args):
        with enricher._accelerator():               # the embed's heavy part
            go.wait(5)
            with mc.held("text", "the embedding step"):
                _load(mc, "lyrics")
    monkeypatch.setattr(enricher, "_fetch", lambda *a: True)    # lyrics stored, to embed
    monkeypatch.setattr(enricher, "_embed_lyrics", embed)
    enricher.submit(types.SimpleNamespace(track_id="t1", title="Song", artist="Someone",
                                          album=None, duration=200.0))
    assert _until(lambda: mc.holders("text") == ["a stream's lyrics"])
    go.set()
    assert _until(lambda: enricher._hold is None and not mc.resident("text"))
    enricher.stop()


# -- the music's wait gives the models back on every road (MODELS-RUN-1) ------------------

@pytest.fixture
def listening():
    from desktop.p2p import load_meter
    yield load_meter.listening
    load_meter.listening.set(False)


def test_a_streams_hold_lapses_at_a_wait_between_two_spooled_jobs(mc, monkeypatch, tmp_path,
                                                                    listening):
    """T12: the first job's end finds HQPlayer playing here: the next job
    waits for its stop holding nothing, and takes the models again after it."""
    from streaming import enrichment
    import provenance
    monkeypatch.setattr(provenance, "fingerprinter", lambda: types.SimpleNamespace(ok=True))
    enricher = enrichment.PreviewEnricher(tmp_path)
    done, first = [], threading.Event()

    def enrich(track_id, *args):
        _load(mc, "clap")
        done.append((track_id, tuple(mc.holders("clap"))))
        if len(done) == 1:
            listening.set(True)                     # the music starts during the first job
            first.set()
        return True
    monkeypatch.setattr(enricher, "_enrich", enrich)
    one, two = str(uuid.uuid4()), str(uuid.uuid4())
    for track in (one, two):
        enricher.submit(track, b"flac", (180.0,), True, "demo")
    assert first.wait(5)
    assert _until(lambda: enricher._hold is None and not mc.resident("clap"))
    assert mc.holders("clap") == [] and len(done) == 1
    listening.set(False)
    assert _until(lambda: len(done) == 2)
    assert done == [(one, ("a stream's analysis",)), (two, ("a stream's analysis",))]
    assert _until(lambda: enricher._hold is None and not mc.resident("clap"))
    enricher.stop()


def test_a_streams_lyrics_wait_for_the_stop_and_hold_the_encoder_only_after_it(mc, monkeypatch,
                                                                              listening):
    """T13: a job that comes while HQPlayer plays here fetches at once (B-236
    O1: metadata the assistant reads) and embeds at its stop, holding BGE-M3
    from there."""
    from streaming import enrichment
    enricher = enrichment.PreviewLyricsEnricher()
    began, fetched = [], []

    def embed(*args):
        with enricher._accelerator():
            began.append(tuple(mc.holders("text")))
    monkeypatch.setattr(enricher, "_fetch", lambda *a: fetched.append(a[0]) or True)
    monkeypatch.setattr(enricher, "_embed_lyrics", embed)
    listening.set(True)
    enricher.submit(types.SimpleNamespace(track_id="t1", title="Song", artist="Someone",
                                          album=None, duration=200.0))
    assert _until(lambda: fetched == ["t1"])
    assert not _until(lambda: began, timeout=0.5)
    assert mc.holders("text") == [] and enricher._hold is None
    listening.set(False)
    assert _until(lambda: began == [("a stream's lyrics",)])
    assert _until(lambda: enricher._hold is None)
    enricher.stop()


def test_a_stream_job_waiting_for_the_accelerator_holds_no_model(mc, monkeypatch, tmp_path):
    """Round 1's M1: a person's run keeps the lane through its wait for the
    music, so a job queued behind it waits as long as the listening. It
    waits holding nothing — the hold its queue carried from the job before
    is let go there, and taken again once its turn comes."""
    import device
    import provenance
    from streaming import enrichment
    monkeypatch.setattr(device, "_lane", device._Lane())
    monkeypatch.setattr(provenance, "fingerprinter", lambda: types.SimpleNamespace(ok=True))
    enricher = enrichment.PreviewEnricher(tmp_path)
    turn, run_done, seen = threading.Event(), threading.Event(), []

    def the_run():
        with device.heavy_pass("the analysis run's audio half"):
            turn.set()
            run_done.wait(10)

    def enrich(track_id, *args):
        _load(mc, "clap")
        seen.append(tuple(mc.holders("clap")))
        if len(seen) == 1:                          # the run asks for the lane meanwhile
            threading.Thread(target=the_run, daemon=True).start()
            assert _until(device.heavy_pass_wanted)
    monkeypatch.setattr(enricher, "_enrich", enrich)
    for _ in range(2):
        enricher.submit(str(uuid.uuid4()), b"flac", (180.0,), True, "demo")
    assert turn.wait(10)                            # the run holds the lane, the second job waits
    assert _until(lambda: enricher._hold is None and not mc.resident("clap"))
    assert mc.holders("clap") == [] and len(seen) == 1
    run_done.set()
    assert _until(lambda: len(seen) == 2)
    assert seen == [("a stream's analysis",)] * 2
    assert _until(lambda: enricher._hold is None)
    enricher.stop()


@pytest.fixture
def weights(mc, monkeypatch):
    """The three model modules' loads made of tensors of the test's own (no
    model files here): `weights.mib` each, every load said in `weights.loads`
    by the model's name, the module caches the test's own."""
    pytest.importorskip("torch")
    clap_model = pytest.importorskip("clap_model")
    text_embedder = pytest.importorskip("text_embedder")
    import instrument_tagger
    ns = types.SimpleNamespace(loads=[], mib=32)

    class Weights:
        def __init__(self, model):
            import torch
            ns.loads.append(model)
            self.tensor = torch.ones(ns.mib * MIB // 4, dtype=torch.float32)

        def to(self, device):
            return self

        def eval(self):
            return self

    def from_hub(load, name, **kw):
        owner = getattr(load, "__self__", load).__name__
        if owner == "ClapProcessor":
            return types.SimpleNamespace()
        return Weights({"ClapModel": "clap", "SentenceTransformer": "text"}[owner])

    class Pair:
        def __init__(self, device):
            self.weights = None

        @staticmethod
        def fetch():
            pass

        def load(self):
            self.weights = Weights("tagger")

        def unload(self):
            self.weights = None

    ensemble_instruments = pytest.importorskip("ensemble_instruments")
    monkeypatch.setattr(ensemble_instruments, "InstrumentEnsembleTagger", Pair)
    monkeypatch.setattr(mc, "fetch", lambda name: None)
    monkeypatch.setattr(mc, "from_hub", from_hub)
    for module in (clap_model, text_embedder, instrument_tagger):
        monkeypatch.setattr(module, "_cache", {})
    ns.cached = lambda: {"clap": next(iter(clap_model._cache.values()), (None, None))[1],
                         "text": next(iter(text_embedder._cache.values()), None),
                         "tagger": next(iter(instrument_tagger._cache.values()), None)}
    return ns


def _generators():
    """The five classes that use a model, as the passes and the stream's
    analysis make them, and the search's wrappers."""
    from audio_analysis import AudioAnalyzer
    from embeddings import AudioEmbeddingGenerator
    from enrichment_embeddings import _BaseEnrichmentGenerator
    from lyrics_embeddings import LyricsEmbeddingGenerator
    from text_embeddings import TextEmbeddingGenerator
    return [("clap", AudioEmbeddingGenerator(device="cpu")),
            ("tagger", AudioAnalyzer(device="cpu")),
            ("text", TextEmbeddingGenerator(device="cpu")),
            ("text", LyricsEmbeddingGenerator(device="cpu")),
            ("text", _BaseEnrichmentGenerator(device="cpu"))]


def test_no_generator_keeps_a_model_of_its_own(mc, weights):
    """T5: a generator alive across a give-back holds nothing of the model:
    its weights go, and its next use loads them again."""
    for model, generator in _generators():
        with mc.held(model, "a pass"):
            generator.load_model()
            gone = weakref.ref(weights.cached()[model])
        assert _until(lambda: not mc.resident(model)), model
        gc.collect()
        assert gone() is None, f"{type(generator).__name__} kept {model}"
        with mc.held(model, "the pass after the wait"):
            generator.load_model()
            assert weights.cached()[model] is not None
        assert _until(lambda: not mc.resident(model))
    assert weights.loads == ["clap", "clap", "tagger", "tagger"] + ["text"] * 6
    for key in ("clap", "enrichment", "lyrics"):          # the search's wrappers
        model = mc.MODEL_OF[key]
        with mc.held(model, "a search"):
            wrapper = mc.get_model(key, mc.LOADERS[key])
            gone = weakref.ref(weights.cached()[model])
        assert _until(lambda: not mc.resident(model))
        gc.collect()
        assert gone() is None, f"the {key} wrapper kept {model}"
        del wrapper


def test_a_lapsed_hold_counts_out_and_in_and_ends_once(mc):
    hold = mc.Hold(("clap", "text"), "the analysis run's audio half")
    _load(mc, "clap")
    hold.let_go()
    hold.let_go()                                   # said twice: once
    assert mc.holders("clap") == []
    assert _until(lambda: not mc.resident("clap"))
    hold.add("tagger")                              # lapsed: counted in at its taking again
    assert mc.holders("tagger") == []
    hold.take_again()
    hold.take_again()
    assert [mc.holders(m) for m in ("clap", "text", "tagger")] == [
        ["the analysis run's audio half"]] * 3
    hold.let_go()
    hold.end()                                      # ended while lapsed: nothing counted twice
    hold.take_again()                               # an ended hold is not taken again
    assert [mc.holders(m) for m in ("clap", "text", "tagger")] == [[]] * 3


# -- a person's analysis run at the music's wait (T1-T4) -----------------------------------

AUDIO = "the analysis run's audio half"
TEXT = "the analysis run's text half"


@pytest.fixture
def a_run(mc, weights, monkeypatch, listening):
    """run_parallel_enrichment whose passes are fakes that use the real
    generators batch by batch: each made once, alive across its seams as a
    pass's is, the models read through it. After a pass's first batch HQPlayer
    starts here (`run.waits` says which pass waits); the test looks, then stops
    it (`listening.set(False)`)."""
    import queue
    import audio_analysis
    import embeddings
    import enrichment_embeddings
    import hardware_profile
    import lyrics_embeddings
    import notary
    import text_embeddings
    import track_enrichment
    from canon import migrations
    from routers import settings as settings_router
    weights.mib = 64                # a model left behind is twice the tolerance
    made = dict((type(g).__name__, g) for _, g in _generators())
    ns = types.SimpleNamespace(waits=queue.Queue(), lines=[], used={}, batches={})

    def a_pass(name, model, generator, batches=2):
        def generate(cancel_flag=None, **kw):
            for b in range(1, batches + 1):
                if cancel_flag():
                    break
                generator.load_model()                      # the batch reads its model
                ns.batches.setdefault(name, []).append((tuple(mc.holders(model)),
                                                        list(weights.loads)))
                ns.used.setdefault(name, []).append(weakref.ref(weights.cached()[model]))
                if b == 1:
                    listening.set(True)
                    ns.waits.put(name)
            return {"success": b}
        return generate

    monkeypatch.setattr(hardware_profile, "resolve", lambda: hardware_profile.HardwareProfile(
        name="full", source="auto", device="cpu", accel_name=None, accel_memory_gb=16.0,
        ram_gb=64.0, cores=8, models="on"))
    monkeypatch.setattr(settings_router, "instruments_on", lambda: True)
    monkeypatch.setattr(migrations, "normalize_artists", lambda db, pass1: {})
    monkeypatch.setattr(notary, "wake", lambda *a, **kw: None)
    monkeypatch.setattr(embeddings, "newest_file_id", lambda db: 0)
    monkeypatch.setattr(embeddings, "sonic_work_since", lambda *a: False)
    monkeypatch.setattr(embeddings, "AudioEmbeddingGenerator", lambda: types.SimpleNamespace(
        sonic_pass=a_pass("sonic", "clap", made["AudioEmbeddingGenerator"])))
    monkeypatch.setattr(audio_analysis, "AudioAnalyzer", lambda: types.SimpleNamespace(
        instrument_pass=a_pass("instruments", "tagger", made["AudioAnalyzer"])))
    monkeypatch.setattr(text_embeddings, "generate_text_embeddings",
                        a_pass("titles", "text", made["TextEmbeddingGenerator"]))
    monkeypatch.setattr(lyrics_embeddings, "generate_lyrics_embeddings", lambda **kw: {})
    monkeypatch.setattr(enrichment_embeddings, "generate_all_enrichment_embeddings",
                        lambda **kw: {})
    result, cancel = {}, threading.Event()
    ns.thread = threading.Thread(target=lambda: result.update(
        track_enrichment.run_parallel_enrichment(skip_lyrics=True,
                                                 cancel_flag=cancel.is_set,
                                                 progress_cb=ns.lines.append)), daemon=True)
    ns.result = result
    yield ns
    cancel.set()                    # a test that failed half-way leaves no run behind it
    listening.interrupt()
    if ns.thread.is_alive():
        ns.thread.join(10)


def test_a_run_a_person_starts_in_the_quiet_hours_waits_for_their_end_and_says_until_when(
        mc, weights, a_run, listening):
    """QUIET-PI-1: "Analyse library" pressed at night waits before its first
    turn, its line says until when, and it runs from the hours' end — each
    pass then meeting the music after its first batch, as the fixture plays."""
    import device
    listening.set_quiet("08:00")
    try:
        a_run.thread.start()
        assert _until(lambda: a_run.lines and a_run.lines[-1] == "Waits for the quiet hours to end at 08:00")
        assert a_run.batches == {} and device._lane.holder is None     # no turn taken in the night
        listening.set_quiet(None)
        for name in ("sonic", "instruments", "titles"):
            assert a_run.waits.get(timeout=10) == name
            listening.set(False)
        a_run.thread.join(10)
        assert a_run.result["gpu"] == {"sonic": {"success": 2}, "instruments": {"success": 2}}
    finally:
        listening.set_quiet(None)


def test_a_run_a_person_starts_in_the_wait_after_the_music_runs_at_once(
        mc, weights, a_run, listening):
    """LISTEN-YIELD-2 (the design session, 2026-12-12): the wait after the
    music spares a pause a model's load, and a person who pressed Analyse
    chose "now": the run takes its turn at once inside that wait, and goes
    on at each stop of the music, whose new wait holds it neither."""
    listening.set_tail(3600)
    listening.set(True)
    listening.set(False)
    assert listening.holds(quiet=True, tail=True)
    try:
        a_run.thread.start()
        for name in ("sonic", "instruments", "titles"):
            assert a_run.waits.get(timeout=10) == name
            listening.set(False)
        a_run.thread.join(10)
        assert not a_run.thread.is_alive()
        assert a_run.result["gpu"] == {"sonic": {"success": 2}, "instruments": {"success": 2}}
        assert not any(line.startswith("Waits 60 min") for line in a_run.lines)
    finally:
        listening.set_tail(0)


@pytest.mark.parametrize("mode", ["when needed", "kept",
                                  "kept, then when needed during the wait",
                                  "when needed, then kept during the wait"])
@pytest.mark.skipif(not Path("/proc/self/smaps_rollup").exists(), reason="Linux's smaps_rollup")
def test_a_runs_models_are_given_back_at_the_musics_wait_and_loaded_again_at_its_stop(
        mc, weights, a_run, listening, mode):
    """T1-T4: at each half's wait the run, held, holds its models no more —
    in "when needed" they are given back, their memory with them, though the
    generators that used them live on; kept, they stay. The lane stays the
    run's. At the stop the next batch loads what it uses, and the run ends as
    an unbroken one."""
    import device
    from desktop.p2p import load_meter
    mc.set_kept(mode.startswith("kept"))
    gc.collect()
    base = _anonymous_mib()
    a_run.thread.start()
    for name, model, half in (("sonic", "clap", AUDIO), ("instruments", "tagger", AUDIO),
                              ("titles", "text", TEXT)):
        assert a_run.waits.get(timeout=10) == name
        assert _until(lambda: a_run.lines and a_run.lines[-1] == load_meter.LISTENING_WAIT)
        assert a_run.thread.is_alive() and device._lane.holder == half
        assert mc.holders(model) == []                     # the run's hold lapsed
        if mode == "kept, then when needed during the wait":
            mc.set_kept(False)                              # what nothing holds goes now
        given_back = not mc.kept()
        if given_back:
            assert _until(lambda: not any(mc.resident(m) for m in mc.MODELS))
            gc.collect()
            assert a_run.used[name][-1]() is None           # the generator kept nothing
            assert _anonymous_mib() - base < 32
        else:
            assert not _until(lambda: not mc.resident(model), timeout=0.3)
            assert a_run.used[name][-1]() is not None
        if mode == "when needed, then kept during the wait" and given_back:
            mc.set_kept(True)                               # loads nothing by itself
            assert not _until(lambda: mc.resident(model), timeout=0.3)
        loads = list(weights.loads)
        listening.set(False)
        assert _until(lambda: len(a_run.used[name]) == 2)
        holders, loaded = a_run.batches[name][1]
        assert holders == (half,)                          # taken again after the wait
        # loaded again by the next batch where it went; kept, nothing to load
        assert loaded == loads + ([model] if given_back else [])
    a_run.thread.join(10)
    assert not a_run.thread.is_alive()
    assert a_run.result["gpu"] == {"sonic": {"success": 2}, "instruments": {"success": 2}}
    assert a_run.result["text_embeddings"] == {"success": 2}
    mc.set_kept(False)
    assert _until(lambda: not any(mc.resident(m) for m in mc.MODELS))


# -- the query: its hold across build and bind, `wait` (real DB) --------------------------

@pytest.fixture
def db(scratch_dsn, monkeypatch):
    psycopg2 = pytest.importorskip("psycopg2")
    import psycopg2.pool
    from urllib.parse import urlparse
    import db_pool
    from config import settings
    url = urlparse(scratch_dsn)
    for key, value in dict(postgres_host=url.hostname, postgres_port=url.port,
                           postgres_user=url.username, postgres_password=url.password,
                           postgres_db=url.path.lstrip("/")).items():
        monkeypatch.setattr(settings, key, value)
    pool = psycopg2.pool.ThreadedConnectionPool(1, 3, dsn=scratch_dsn)
    monkeypatch.setattr(db_pool, "_pool", pool)
    # run_search's own sessions on the module's database, as the search
    # gates' tests have them
    database = pytest.importorskip("database")
    from sqlalchemy.orm import sessionmaker
    engine = database.make_engine(scratch_dsn)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine))
    yield
    pool.closeall()
    engine.dispose()


@pytest.fixture
def on_node(monkeypatch):
    import hardware_profile
    monkeypatch.setattr(hardware_profile, "resolve", lambda: hardware_profile.HardwareProfile(
        name="standard", source="auto", device="cpu", accel_name=None, accel_memory_gb=6.0,
        ram_gb=16.0, cores=4, models="on"))


_VECTOR = "[" + ",".join(["0"] * 1023 + ["1"]) + "]"


def test_a_query_holds_its_model_from_the_sqls_assembly_to_its_rows(mc, db, on_node, monkeypatch):
    discovery = pytest.importorskip("routers.discovery")
    import discovery_engine
    monkeypatch.setitem(mc.LOADERS, "enrichment", lambda: Big())
    at_bind = []

    def encode(q):
        # Asked to give the model back here, between build() and the binds:
        # the query's hold refuses it, and the vector is the query's own
        mc._give_back("text")
        at_bind.append((mc.is_loaded("enrichment"), tuple(mc.holders("text"))))
        return _VECTOR
    monkeypatch.setattr(discovery_engine, "_encode_bge", encode)
    answer = discovery.run_search("artist", q="a band from Manchester", scope="bio", wait=True)
    assert answer["status"] == "ok" and not answer["warming"] and not answer["failed"]
    assert at_bind and set(at_bind) == {(True, ("a search",))}
    assert _until(lambda: not mc.resident("text"))   # the query's end gave it back


def test_a_cold_query_says_what_it_waits_for_and_wait_loads_it_first(mc, db, on_node, monkeypatch):
    discovery = pytest.importorskip("routers.discovery")
    import discovery_engine
    monkeypatch.setattr(discovery_engine, "_kick_model", lambda key: None)
    monkeypatch.setattr(discovery_engine, "_encode_bge", lambda q: _VECTOR)
    answer = discovery.run_search("artist", q="a band", scope="bio")
    assert (answer["warming"], answer["warming_for"]) == (True, ["enrichment"])
    monkeypatch.setitem(mc.LOADERS, "enrichment", lambda: Big())
    answer = discovery.run_search("artist", q="a band", scope="bio", wait=True)
    assert (answer["warming"], answer["warming_for"], answer["failed"]) == (False, [], False)


def test_a_cold_lyrics_query_waits_for_its_model_and_finds_a_peers_vector(mc, db, on_node,
                                                                            monkeypatch, scratch_dsn):
    """S9 of LYRICS-1: the first lyrics search on a cold model is never an
    empty answer — it says what it waits for (the page runs it again on the
    model's event), and run once the model is in it finds a lyric vector a
    peer sealed, with no text on this node, over the halfvec index."""
    discovery = pytest.importorskip("routers.discovery")
    import discovery_engine
    import psycopg2
    from desktop.p2p import record_sig as rs
    monkeypatch.setattr(discovery_engine, "_kick_model", lambda key: None)
    monkeypatch.setattr(discovery_engine, "_encode_lyrics", lambda q: _VECTOR)
    track = str(uuid.uuid4())
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'sung elsewhere')", (track,))
            cur.execute("INSERT INTO embedding_models (id, name, dimension) VALUES (%s, %s, 1024) "
                        "ON CONFLICT DO NOTHING", (rs.LYRICS_MODEL_UUID, rs.LYRICS_MODEL_NAME))
            cur.execute("""INSERT INTO lyrics_embeddings (track_id, model_id, vector, chunk_index, chunks,
                                                          text_source, text_sha256, text_rule,
                                                          terms_version, imported)
                           VALUES (%s, %s, %s::halfvec, 0, 1, 'lrclib', %s, 1, 1, true)""",
                        (track, rs.LYRICS_MODEL_UUID, _VECTOR, "cd" * 32))
        answer = discovery.run_search("track", lyrics="a line I half remember")
        assert (answer["warming"], answer["warming_for"]) == (True, ["lyrics"])
        monkeypatch.setitem(mc.LOADERS, "lyrics", lambda: Big())
        answer = discovery.run_search("track", lyrics="a line I half remember", wait=True)
        assert not answer["warming"]
        assert [r["track_id"] for r in answer["results"]] == [track]
    finally:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM tracks WHERE id = %s", (track,))
        conn.close()


def test_a_load_that_fails_is_said_not_waited_for_again(mc, db, on_node, monkeypatch, caplog):
    discovery = pytest.importorskip("routers.discovery")
    import discovery_engine
    import assistant_queries as aq
    monkeypatch.setattr(discovery_engine, "_kick_model", lambda key: None)

    def broken():
        raise OSError("the model's files are not in the cache")
    monkeypatch.setitem(mc.LOADERS, "enrichment", broken)
    answer = discovery.run_search("artist", q="a band", scope="bio", wait=True)
    assert answer["failed"] and not answer["warming"]
    assert "could not be loaded" in aq.search_note(answer)
    assert "did not load for a search" in caplog.text


def test_the_assistants_tools_wait_for_their_load():
    mcp = (REPO / "mcp" / "assistant_server.py").read_text(encoding="utf-8")
    assert '"wait": 1' in mcp and "timeout=SEARCH_LOAD_TIMEOUT_S" in mcp
    tools = (BACKEND / "tools" / "definitions.py").read_text(encoding="utf-8")
    assert 'run_search(target, wait=True, place="assistant", **params)' in tools


# -- the setting ----------------------------------------------------------------------------

def test_the_default_is_kept_on_full_and_standard_and_when_needed_on_lite():
    import hardware_profile

    def profile(name):
        return hardware_profile.HardwareProfile(
            name=name, source="auto", device="cpu", accel_name=None, accel_memory_gb=8.0,
            ram_gb=16.0, cores=4, models="on")
    assert [profile(n).models_kept_by_default for n in ("full", "standard", "lite")] == [True, True, False]


def test_the_switch_applies_without_a_restart(mc, monkeypatch):
    settings_router = pytest.importorskip("routers.settings")
    import hardware_profile
    written, prewarmed = {}, []
    monkeypatch.setattr(hardware_profile, "resolve", lambda: hardware_profile.HardwareProfile(
        name="full", source="auto", device="cpu", accel_name=None, accel_memory_gb=8.0,
        ram_gb=16.0, cores=4, models="on"))
    monkeypatch.setattr(settings_router, "_write", lambda key, value: written.__setitem__(key, value))
    monkeypatch.setattr(settings_router, "_hardware_state", lambda: {"ok": True})
    monkeypatch.setattr(mc, "prewarm", lambda keys: prewarmed.append(tuple(keys)))
    mc.set_kept(True)
    _load(mc, "clap")
    settings_router.put_models_kept(settings_router.ModelsKeptPrefs(kept=False))
    assert written == {"compute.models_kept": False} and not mc.kept()
    assert _until(lambda: not mc.resident("clap"))
    settings_router.put_models_kept(settings_router.ModelsKeptPrefs(kept=True))
    assert mc.kept() and _until(lambda: prewarmed == [("clap", "enrichment", "lyrics", "translate")])


def test_no_switch_where_no_model_runs(mc, monkeypatch):
    settings_router = pytest.importorskip("routers.settings")
    import hardware_profile
    monkeypatch.setattr(hardware_profile, "resolve", lambda: hardware_profile.HardwareProfile(
        name="lite", source="auto", device="cpu", accel_name=None, accel_memory_gb=4.0,
        ram_gb=4.0, cores=4, models="off"))
    with pytest.raises(settings_router.HTTPException) as refused:
        settings_router.put_models_kept(settings_router.ModelsKeptPrefs(kept=True))
    assert refused.value.status_code == 409
