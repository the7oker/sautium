"""A background pass's forward stops at the model's next operation once its
stop is set (LISTEN-YIELD-2, B-417).

On the master, a Raspberry Pi 5 with HQPlayer on it, the bio pass read its
stop only at a batch's seam, and a batch of five chunks ran 3.5 min on the
CPU: the pass went on 56 s after Play while HQPlayer stuttered. Now every
torch module's forward reads the stop of the pass on its thread
(device.watch_forwards, from a model's load), read only where a pass set it
(device.cut_forwards): the time from the stop to the pass's exit is within
one layer's, and a person's search on the same model, on another thread,
reads no stop and runs to its end.

A real transformer (BERT's layers, built from a config: no download) on the
CPU, through the text encoder's own encode; the switch is the node's
(load_meter.listening), set from another thread as the player's status says
it."""

import sys
import threading
import time
from pathlib import Path

import pytest

torch = pytest.importorskip("torch")
transformers = pytest.importorskip("transformers")

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import device  # noqa: E402
from desktop.p2p import load_meter  # noqa: E402

LAYERS = 8
# Words of a text of about TOKENS tokens: a forward of a few of them takes
# tens of milliseconds a layer on a CPU
TOKENS = 384


@pytest.fixture(scope="module")
def encoder(tmp_path_factory):
    """A sentence-transformers encoder over a BERT of LAYERS layers, random
    weights and a vocabulary of a few words, watched as a load watches it
    (text_embedder._load)."""
    from sentence_transformers import SentenceTransformer, models
    torch.manual_seed(0)
    where = tmp_path_factory.mktemp("bert")
    words = ["[PAD]", "[UNK]", "[CLS]", "[SEP]", "[MASK]"] + [f"w{i}" for i in range(64)]
    (where / "vocab.txt").write_text("\n".join(words) + "\n")
    transformers.BertTokenizer(str(where / "vocab.txt")).save_pretrained(str(where))
    config = transformers.BertConfig(vocab_size=len(words), hidden_size=384, num_hidden_layers=LAYERS,
                                     num_attention_heads=6, intermediate_size=1536,
                                     max_position_embeddings=512)
    transformers.BertModel(config).save_pretrained(str(where))
    body = models.Transformer(str(where), max_seq_length=512)
    model = SentenceTransformer(modules=[body, models.Pooling(384)], device="cpu")
    device.watch_forwards()
    return model


def _texts(n=4):
    return [" ".join(f"w{(i + j) % 64}" for j in range(TOKENS - 2)) for i in range(n)]


def _layer_times(model) -> list:
    """Each encoder layer's wall time in its forwards, as a hook after it
    reads it: (layer, seconds)."""
    times, began = [], {}
    layers = model[0].auto_model.encoder.layer
    handles = []
    for i, layer in enumerate(layers):
        handles.append(layer.register_forward_pre_hook(
            lambda m, a, i=i: began.__setitem__(i, time.perf_counter())))
        handles.append(layer.register_forward_hook(
            lambda m, a, o, i=i: times.append((i, time.perf_counter() - began[i]))))
    return times, handles


def test_every_forward_of_the_process_is_watched_once(encoder):
    def watched():
        return list(torch.nn.modules.module._global_forward_pre_hooks.values()).count(device._at_module)
    assert watched() == 1
    device.watch_forwards()                         # each load calls it: once a process
    assert watched() == 1


def test_a_pass_leaves_its_forward_within_a_layer_of_the_play(encoder):
    """The pass's stop as the background text half reads it (the switch's
    heavy reasons); the play comes from another thread while the forward
    runs. The time from the play to the pass's exit is bounded by one
    layer's (measured here: the longest layer of the same forwards)."""
    import text_embedder
    times, handles = _layer_times(encoder)
    try:
        # a forward's layers as this machine runs them, nothing cut
        text_embedder.encode(encoder, _texts(), batch_size=4, device="cpu")
        whole = [t for _, t in times]
        times.clear()
        layer = max(whole)

        out = {}

        def the_pass():
            with device.cut_forwards(lambda: load_meter.listening.holds(quiet=True, tail=True)):
                try:
                    text_embedder.encode(encoder, _texts(), batch_size=4, device="cpu")
                    out["ended"] = "whole"
                except device.ForwardCut:
                    out["ended"] = "cut"
            out["at"] = time.perf_counter()

        t = threading.Thread(target=the_pass)
        t.start()
        # the play after a few layers of the forward
        while len(times) < 3 and t.is_alive():
            time.sleep(0.001)
        played = time.perf_counter()
        load_meter.listening.set(True)
        t.join(30)
        assert out["ended"] == "cut"
        stop_s = out["at"] - played
        print(f"\nlayer {layer * 1000:.0f} ms at most ({len(whole)} layers a forward of "
              f"{sum(whole) * 1000:.0f} ms); the pass left {stop_s * 1000:.0f} ms after the play, "
              f"{len(times)} layers run")
        assert len(times) < LAYERS
        assert stop_s <= layer * 1.5 + 0.1, (stop_s, layer)
    finally:
        for h in handles:
            h.remove()


def test_a_persons_encode_on_the_same_model_reads_no_stop(encoder):
    """The models are shared: while a pass's stop is set, a search's query
    on another thread runs to its end, and so does one on the pass's own
    thread after its block."""
    import text_embedder
    load_meter.listening.set(True)
    stopped, searched = threading.Event(), threading.Event()
    seen = {}

    def a_held_pass():
        with device.cut_forwards(lambda: load_meter.listening.active):
            try:
                text_embedder.encode(encoder, _texts(1), batch_size=1, device="cpu")
            except device.ForwardCut:
                seen["pass"] = "cut"
            stopped.set()
            searched.wait(30)           # its stop still set while the search runs
        vectors, _ = text_embedder.encode(encoder, _texts(1), batch_size=1, device="cpu")
        seen["after"] = vectors[0].shape

    t = threading.Thread(target=a_held_pass)
    t.start()
    assert stopped.wait(30) and seen["pass"] == "cut"
    vectors, left = text_embedder.encode(encoder, _texts(1), batch_size=1, device="cpu")
    searched.set()
    t.join(30)
    assert not left and vectors[0].shape == (384,) and seen["after"] == (384,)


def test_a_forward_on_another_thread_reads_none_of_this_threads_stop(encoder):
    """The stop rides the thread that set it: a thread the pass starts
    begins with no stop (a context variable is copied into no thread)."""
    import text_embedder
    out = {}
    with device.cut_forwards(lambda: True):
        def other():
            vectors, _ = text_embedder.encode(encoder, _texts(1), batch_size=1, device="cpu")
            out["vectors"] = vectors
        t = threading.Thread(target=other)
        t.start()
        t.join(30)
        with pytest.raises(device.ForwardCut):
            text_embedder.encode(encoder, _texts(1), batch_size=1, device="cpu")
    assert out["vectors"][0].shape == (384,)


def test_a_cut_is_no_failure_an_except_exception_could_take():
    """A pass's handlers that count a row or a track failed (`except
    Exception`) never take a cut: only the pass that set the stop does."""
    assert not issubclass(device.ForwardCut, Exception)


def test_the_text_encoder_and_the_audio_models_watch_the_forwards_at_their_load():
    """Every model a background pass runs is loaded through a watch of the
    process's forwards: the text encoder, CLAP, AST and PaSST (read off their
    loaders' source: a load here would fetch them)."""
    import ast
    calls = {}
    for name in ("text_embedder.py", "clap_model.py", "ensemble_instruments.py"):
        tree = ast.parse((BACKEND / name).read_text(encoding="utf-8"))
        calls[name] = sum(1 for node in ast.walk(tree) if isinstance(node, ast.Call)
                          and getattr(node.func, "id", None) == "watch_forwards")
    assert calls == {"text_embedder.py": 1, "clap_model.py": 1, "ensemble_instruments.py": 1}
