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
    for name, value in (("_cache", {}), ("_load_events", {}), ("_owed", set()),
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
    return mc.get_model(key, lambda: Big(device))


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


def test_a_reference_the_design_missed_is_said_as_an_error(mc, caplog):
    with mc.held("clap", "a search"):
        kept_by_mistake = _load(mc, "clap")
    with caplog.at_level("ERROR", logger="model_cache"):
        assert _until(lambda: not mc.is_loaded("clap"))
        assert _until(lambda: any("still referenced" in r.message for r in caplog.records))
    assert "CLAP is still referenced" in caplog.text
    del kept_by_mistake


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
        assert _until(lambda: be.status()["waiting"] == "listening")
        assert _until(lambda: not mc.resident("text")) and be._drain_hold is None
    finally:
        load_meter.listening.set(False)
    t.join(5)
    assert not t.is_alive()
    be._run_local_model_steps()                      # the music stopped: the next text half
    assert mc.holders("text") == ["the background text half's drain"] and mc.resident("text")
    be._end_the_drain()


def test_the_loop_ends_the_drain_at_a_pass_with_no_backlog_and_at_its_stop():
    source = (BACKEND / "background_enrichment.py").read_text(encoding="utf-8")
    loop = source[source.index("def _loop()"):source.index("def start()")]
    assert loop.index("if backlog:\n                continue") < loop.index("_end_the_drain()")
    assert loop.count("_end_the_drain()") == 2      # the drain's end, and the loop's finally


# -- the stream enrichers' queues ---------------------------------------------------------

def test_a_streams_analysis_holds_its_models_to_the_queues_drain(mc, monkeypatch, caplog):
    from streaming import enrichment
    import provenance
    monkeypatch.setattr(provenance, "fingerprinter", lambda: types.SimpleNamespace(ok=True))
    caplog.set_level("INFO", logger="model_cache")         # the give-back's word is info
    enricher = enrichment.PreviewEnricher()
    started, go = threading.Event(), threading.Event()

    def enrich(*args):
        started.set()
        go.wait(5)
        enricher._embedder = _load(mc, "clap")       # the worker's own reference
    monkeypatch.setattr(enricher, "_enrich", enrich)
    enricher.submit("t1", b"flac", (180.0,), True, "demo")
    assert started.wait(5)
    assert mc.holders("clap") == ["a stream's analysis"]
    go.set()
    assert _until(lambda: enricher._hold is None and not mc.resident("clap"))
    assert enricher._embedder is None
    # the give-back's own word, once it has looked for survivors
    assert _until(lambda: "CLAP given back" in caplog.text or "still referenced" in caplog.text)
    assert "still referenced" not in caplog.text    # the worker's reference went before the hold
    enricher.stop()


def test_no_timer_waits_for_a_streams_idle():
    source = (BACKEND / "streaming" / "enrichment.py").read_text(encoding="utf-8")
    assert "threading.Timer" not in source and "_IDLE_UNLOAD_SECONDS" not in source


def test_a_streams_lyrics_hold_the_encoder_to_their_queues_drain(mc, monkeypatch):
    from streaming import enrichment
    enricher = enrichment.PreviewLyricsEnricher()
    go = threading.Event()

    def enrich(*args):
        go.wait(5)
        with mc.held("text", "the embedding step"):
            _load(mc, "lyrics")
    monkeypatch.setattr(enricher, "_enrich", enrich)
    enricher.submit(types.SimpleNamespace(track_id="t1", title="Song", artist="Someone",
                                          album=None, duration=200.0))
    assert mc.holders("text") == ["a stream's lyrics"]
    go.set()
    assert _until(lambda: enricher._hold is None and not mc.resident("text"))
    enricher.stop()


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


def test_every_sonic_pass_route_holds_its_model():
    """The old synchronous routes of main.py hold what they load, as the run does."""
    source = (BACKEND / "main.py").read_text(encoding="utf-8")
    route = source[source.index('@app.post("/embeddings/generate")'):source.index('@app.post("/embeddings/generate")') + 1200]
    assert 'model_cache.held("clap", "POST /embeddings/generate")' in route


def test_the_assistants_tools_wait_for_their_load():
    mcp = (REPO / "mcp" / "assistant_server.py").read_text(encoding="utf-8")
    assert '"wait": 1' in mcp and "timeout=SEARCH_LOAD_TIMEOUT_S" in mcp
    tools = (BACKEND / "tools" / "definitions.py").read_text(encoding="utf-8")
    assert "run_search(target, wait=True, **params)" in tools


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
