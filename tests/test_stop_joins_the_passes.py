"""The node's stop waits for the passes that run a model at their seam
(B-293, NODE-FIXES-4).

A batch or a track inside a model runs to its end, and the lifespan joins the
passes' threads — the background loop's text half, the analysis run — with no
timeout before the models and the pool go: a daemon thread still inside torch
when the interpreter finalizes aborts the process (`terminate called without
an active exception`, exit 134 or 139). The stop is asked first, at the top of
the shutdown; the join comes after the other stops and is said in the log at
info with what it waits for.

The passes here are the real loop and the real analysis run's worker, each
with a fake batch held inside the accelerator's lane until the test lets it
end: the stop must wait for it, and the pass must end at the seam after it.
"""

import asyncio
import inspect
import logging
import sys
import threading
import types
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

pytest.importorskip("torch")
pytest.importorskip("sqlalchemy")


class _Said(logging.Handler):
    """Sets `heard` when a record starting with `prefix` is logged — from any
    thread: the stop's own word that it waits."""

    def __init__(self, prefix: str):
        super().__init__(logging.INFO)
        self.prefix, self.heard, self.lines = prefix, threading.Event(), []

    def emit(self, record):
        line = record.getMessage()
        if line.startswith(self.prefix):
            self.lines.append(line)
            self.heard.set()


@pytest.fixture
def said():
    handler = _Said("Stopping: waiting for")
    root = logging.getLogger()
    level = root.level
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    yield handler
    root.removeHandler(handler)
    root.setLevel(level)


@pytest.fixture
def node(monkeypatch):
    """A fresh accelerator lane; the background's share and the release
    check left out (they act on the process and the host)."""
    import device
    import hardware_profile
    from routers import host as host_router
    monkeypatch.setattr(device, "_lane", device._Lane())
    monkeypatch.setattr(hardware_profile, "into_the_share", lambda: None)
    monkeypatch.setattr(hardware_profile, "reshare", lambda: None)
    monkeypatch.setattr(host_router, "check_if_due", lambda: False)
    return device, hardware_profile, _main(monkeypatch)


def _main(monkeypatch):
    monkeypatch.chdir(BACKEND)                  # main mounts static/ relative to its directory
    import main
    return main


def _the_stop(device, main, said) -> threading.Thread:
    """The lifespan's stop as it reaches the passes: asked at its top, then
    joined (main._join_passes) — on a thread, for the test to watch it wait."""
    device.close_heavy_passes()
    background_enrichment = sys.modules["background_enrichment"]
    background_enrichment.stop()
    main._cancel_analysis_run()
    joining = threading.Thread(target=main._join_passes, name="the-stop")
    joining.start()
    assert said.heard.wait(30), "the stop said nothing of what it waits for"
    return joining


def test_the_stop_waits_for_the_background_text_half_to_finish_its_batch(node, monkeypatch, said):
    device, hardware_profile, main = node
    import background_enrichment as be
    inside, release = threading.Event(), threading.Event()
    batches = []

    def batch(limit):
        """A batch of the text half inside the model, until let go."""
        batches.append(limit)
        inside.set()
        assert release.wait(30)
        return {"success": 16}

    monkeypatch.setattr(be, "_LOCAL_MODEL_STEPS", (("text_embeddings", batch, 500),))
    monkeypatch.setattr(be, "_NETWORK_STEPS", ())
    monkeypatch.setattr(hardware_profile, "resolve",
                        lambda: types.SimpleNamespace(ml_available=True, name="lite"))
    monkeypatch.setattr(be, "_thread", None)
    assert be.start()
    assert inside.wait(30)
    loop = be._thread

    joining = _the_stop(device, main, said)
    # The batch is held: the stop cannot have ended, nor the loop
    assert joining.is_alive() and loop.is_alive()
    assert said.lines == ["Stopping: waiting for the background enrichment to finish its batch "
                          "(text_embeddings)"]
    release.set()
    joining.join(30)
    assert not joining.is_alive() and not loop.is_alive()
    # ended at the seam after the batch: no other batch began
    assert len(batches) == 1 and not be.is_running()


def test_the_stop_waits_for_the_analysis_run_to_finish_the_track_it_is_on(node, monkeypatch, said):
    device, hardware_profile, main = node
    import track_enrichment
    from playback import hqp_benchmark
    inside, release = threading.Event(), threading.Event()
    tracks = []

    def run_parallel_enrichment(*, cancel_flag, progress_cb, **kw):
        """The sonic pass: a track at a time inside the model, its seam the
        lane's give-way."""
        with device.heavy_pass("the analysis run's sonic pass", stop=cancel_flag) as held:
            assert held
            for n in range(1, 41):
                progress_cb(f"Sonic: {n}/40")
                inside.set()
                assert release.wait(30)
                tracks.append(n)
                if cancel_flag() or not device.give_way(stop=cancel_flag):
                    break
        return {"gpu": {"sonic": {"success": len(tracks)}}}

    monkeypatch.setattr(track_enrichment, "run_parallel_enrichment", run_parallel_enrichment)
    monkeypatch.setattr(hardware_profile, "resolve", lambda: types.SimpleNamespace(
        models="on", local_analysis=True, ml_available=True, name="lite"))
    monkeypatch.setattr(hqp_benchmark, "measures_here", lambda: False)
    monkeypatch.setattr(main, "_enrich_thread", None)
    for key in ("running", "cancel_requested", "step", "progress", "result"):
        monkeypatch.setitem(main._enrich_state, key, main._enrich_state[key])
    assert asyncio.run(main.enrich_start())["success"]
    assert inside.wait(30)
    run = main._enrich_thread

    joining = _the_stop(device, main, said)
    assert joining.is_alive() and run.is_alive()
    assert said.lines == ["Stopping: waiting for the analysis run to finish the track it is on (Sonic: 1/40)"]
    release.set()
    joining.join(30)
    assert not joining.is_alive() and not run.is_alive()
    assert tracks == [1] and main._enrich_state["running"] is False
    assert main._enrich_state["result"]["statistics"]["gpu"]["sonic"]["success"] == 1


def test_the_lifespan_asks_the_stop_first_and_joins_before_the_models_and_the_pool_go(monkeypatch):
    """The order the two tests above take as given, in the lifespan itself:
    the passes are told to stop beside the accelerator's close, at the top;
    joined after the other stops' waits, before model_cache's shutdown and
    the pool's close."""
    main = _main(monkeypatch)
    source = inspect.getsource(main.lifespan)
    shutdown = source[source.index("    yield\n"):]

    def at(text: str) -> int:
        assert shutdown.count(text) == 1, text
        return shutdown.index(text)

    assert at("device.close_heavy_passes()") < at("background_enrichment.stop()") \
        < at("_cancel_analysis_run()") < at("streaming_service.stop_enrichers()")
    assert at("await asyncio.gather(*waits)") < at("await asyncio.to_thread(_join_passes)") \
        < at("model_cache.shutdown()") < at("close_pool()")
