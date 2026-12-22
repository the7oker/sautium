"""Every model loads at a pinned commit, from the cache alone: what its
loaders read at that commit is fetched first (backend/model_cache.py fetch,
HUB_FILES), outside the load lock, and the load reads the cache alone
(from_hub). The name of a model is its identity in the database and
on the network, so the commit is what that identity means; a model with no
pinned commit is not loaded. PaSST's checkpoint, fetched by URL outside the
Hub, is checked by its SHA-256 before anything reads it, where hear21passt
reads it; MADLAD's local conversion is taken only when the prebuilt model is
gone, never on a network that failed, and reads the pinned source's own
folder. On Windows a load's weights are a read-only view of their file
(CRASH-BGE-1)."""

import hashlib
import sys
import threading
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO / "backend") not in sys.path:
    sys.path.insert(0, str(REPO / "backend"))

import model_cache  # noqa: E402

CLAP = "laion/clap-htsat-unfused"
BGE = "BAAI/bge-m3"


@pytest.fixture
def hub(tmp_path, monkeypatch):
    """A Hugging Face cache of the test's own, and a Hub that records what it
    is asked for."""
    hf = pytest.importorskip("huggingface_hub")
    import huggingface_hub.constants
    monkeypatch.setattr(huggingface_hub.constants, "HF_HUB_CACHE", str(tmp_path / "hub"))
    asked = []

    def snapshot(name):
        return (tmp_path / "hub" / f"models--{name.replace('/', '--')}" / "snapshots"
                / model_cache.HUB_REVISIONS[name])

    def cache(name, files):
        for f in files:
            (snapshot(name) / f).parent.mkdir(parents=True, exist_ok=True)
            (snapshot(name) / f).write_bytes(b"")

    def download(name, *, revision, allow_patterns=None, local_files_only=False, **kw):
        if not local_files_only:
            asked.append((name, revision, sorted(allow_patterns or [])))
            if online:
                cache(name, allow_patterns or [])
        return str(snapshot(name))            # offline too: whatever folder there is

    online = True
    monkeypatch.setattr(hf, "snapshot_download", download)
    ns = types.SimpleNamespace(cache=cache, asked=asked, snapshot=snapshot)

    def go_offline(offline=True):
        nonlocal online
        online = not offline

    ns.go_offline = go_offline
    return ns


def test_a_cached_commit_is_read_from_its_snapshot_folder_alone(hub):
    """A folder, not the name: sentence-transformers' processor lookups drop
    the revision and the cache-only flag, and would ask for `main`."""
    calls = []

    def load(name, **kwargs):
        calls.append((name, kwargs))
        return "model"

    hub.cache(CLAP, model_cache.HUB_FILES[CLAP])
    assert model_cache.from_hub(load, CLAP, torch_dtype="bf16") == "model"
    assert calls == [(str(hub.snapshot(CLAP)), {"local_files_only": True, "torch_dtype": "bf16"})]
    assert hub.asked == []


def test_a_cache_without_one_file_of_the_commit_fetches_its_files_then_reads_the_cache(hub):
    """BGE-M3 with its weights but not modules.json loads, as a model
    sentence-transformers makes up; the files come first. The load itself
    fetches nothing: it runs under the models' lock (B-22)."""
    calls = []
    hub.cache(BGE, [f for f in model_cache.HUB_FILES[BGE] if f != "modules.json"])
    with pytest.raises(OSError, match="modules.json"):
        model_cache.from_hub(lambda name, **kw: calls.append(name), BGE)
    assert hub.asked == [] and calls == []
    model_cache.fetch(BGE)
    revision = model_cache.HUB_REVISIONS[BGE]
    assert hub.asked == [(BGE, revision, sorted(model_cache.HUB_FILES[BGE]))]
    model_cache.fetch(BGE)                          # whole: asked nothing again
    assert len(hub.asked) == 1
    assert model_cache.from_hub(lambda name, **kw: calls.append(name) or "model", BGE) == "model"
    assert calls == [str(hub.snapshot(BGE))]


def test_a_partial_cache_that_cannot_be_fetched_is_never_loaded(hub):
    """Offline, snapshot_download hands back the folder it has, unchecked."""
    calls = []
    hub.cache(BGE, [f for f in model_cache.HUB_FILES[BGE] if f != "modules.json"])
    hub.go_offline()
    with pytest.raises(OSError, match="modules.json"):
        model_cache.fetch(BGE)
    with pytest.raises(OSError, match="modules.json"):
        model_cache.from_hub(lambda name, **kw: calls.append(name), BGE)
    assert calls == []


def test_one_fetch_of_a_model_at_a_time_and_a_failed_one_is_tried_again(hub, monkeypatch):
    """Two loads that need one model's files: the second waits for the
    first's fetch, its event, and finds them whole. A fetch that failed
    leaves nothing behind: the next caller tries again."""
    import huggingface_hub
    inner = huggingface_hub.snapshot_download
    entered, go = threading.Event(), threading.Event()

    def slow(name, **kw):
        if not kw.get("local_files_only"):
            entered.set()
            assert go.wait(10)
        return inner(name, **kw)

    monkeypatch.setattr(huggingface_hub, "snapshot_download", slow)
    first = threading.Thread(target=model_cache.fetch, args=(BGE,), daemon=True)
    first.start()
    assert entered.wait(10)
    second = threading.Thread(target=model_cache.fetch, args=(BGE,), daemon=True)
    second.start()
    second.join(0.3)
    assert second.is_alive()                        # waiting for the first's end
    go.set()
    first.join(10)
    second.join(10)
    assert not first.is_alive() and not second.is_alive()
    assert [name for name, _, _ in hub.asked] == [BGE]
    hub.go_offline()
    with pytest.raises(OSError):
        model_cache.fetch(CLAP)
    assert model_cache._fetches == {}
    hub.go_offline(False)
    model_cache.fetch(CLAP)
    assert [name for name, _, _ in hub.asked] == [BGE, CLAP, CLAP]


def test_a_model_with_no_pinned_commit_is_not_loaded():
    with pytest.raises(KeyError):
        model_cache.fetch("someone/else")
    with pytest.raises(KeyError):
        model_cache.from_hub(lambda name, **kw: "model", "someone/else")


def test_every_hub_model_the_node_loads_has_a_pinned_commit():
    from config import settings
    from ensemble_instruments import InstrumentEnsembleTagger
    names = {settings.embedding_model, settings.text_embedding_model,
             InstrumentEnsembleTagger.AST_MODEL_NAME}
    pytest.importorskip("transformers")
    import translation
    names |= {translation.MODEL_ID, translation.CT2_REPO}
    assert names <= set(model_cache.HUB_REVISIONS)
    assert all(len(rev) == 40 for rev in model_cache.HUB_REVISIONS.values())
    assert set(model_cache.HUB_FILES) == set(model_cache.HUB_REVISIONS) - {translation.CT2_REPO}


def test_clap_loads_at_its_pinned_commit(hub, monkeypatch):
    pytest.importorskip("transformers")
    import clap_model
    hub.cache(CLAP, model_cache.HUB_FILES[CLAP])
    seen = []

    class Fake:
        @classmethod
        def from_pretrained(cls, name, **kwargs):
            seen.append((cls.__name__, name, kwargs.get("revision"), kwargs.get("local_files_only")))
            return types.SimpleNamespace(to=lambda device: types.SimpleNamespace(eval=lambda: None))

    monkeypatch.setattr(clap_model, "ClapProcessor", type("ClapProcessor", (Fake,), {}))
    monkeypatch.setattr(clap_model, "ClapModel", type("ClapModel", (Fake,), {}))
    monkeypatch.setattr(clap_model, "_cache", {})
    clap_model.get_clap_model(CLAP, "cpu")
    folder = str(hub.snapshot(CLAP))
    assert seen == [("ClapProcessor", folder, None, True), ("ClapModel", folder, None, True)]


# -- PaSST ---------------------------------------------------------------------

@pytest.fixture
def passt(tmp_path, monkeypatch):
    torch = pytest.importorskip("torch")
    import dump_common
    import ensemble_instruments as ei
    monkeypatch.setattr(torch.hub, "get_dir", lambda: str(tmp_path))
    good = b"the pinned checkpoint"
    monkeypatch.setattr(ei, "PASST_CHECKPOINT_SHA256", hashlib.sha256(good).hexdigest())
    served = {"bytes": good, "count": 0}

    def download(url, path, progress_cb=None, *, label, **kw):
        assert url == ei.PASST_CHECKPOINT_URL
        served["count"] += 1
        Path(path).write_bytes(served["bytes"])

    monkeypatch.setattr(dump_common, "download_resumable", download)
    path = tmp_path / "checkpoints" / ei.PASST_CHECKPOINT_URL.rsplit("/", 1)[1]
    path.parent.mkdir(parents=True)
    return types.SimpleNamespace(ei=ei, dump_common=dump_common, path=path, good=good, served=served)


def test_a_passt_checkpoint_that_is_not_the_pinned_file_is_fetched_again(passt):
    passt.path.write_bytes(b"some other weights")
    assert passt.ei.pinned_passt_checkpoint() == passt.path
    assert passt.path.read_bytes() == passt.good
    assert passt.served["count"] == 1


def test_a_downloaded_passt_checkpoint_that_does_not_match_is_refused_and_removed(passt):
    passt.served["bytes"] = b"tampered on the way"
    with pytest.raises(RuntimeError, match="checksum mismatch"):
        passt.ei.pinned_passt_checkpoint()
    assert not passt.path.exists()
    assert list(passt.path.parent.iterdir()) == []


def test_the_pinned_passt_checkpoint_is_the_file_hear21passt_loads(passt, monkeypatch, tmp_path):
    """hear21passt reads its checkpoint through timm's download cache, by the
    URL's file name under torch.hub's folder: the pinned file must be that
    one, or it fetches its own, unchecked."""
    pytest.importorskip("hear21passt")
    import torch
    from hear21passt.models.passt import default_cfgs
    try:
        from timm.models._hub import download_cached_file
    except ImportError:
        from timm.models.hub import download_cached_file
    assert default_cfgs["passt_s_swa_p16_128_ap476"]["url"] == passt.ei.PASST_CHECKPOINT_URL
    monkeypatch.setattr(torch.hub, "_hub_dir", str(tmp_path))
    passt.path.write_bytes(passt.good)
    assert Path(download_cached_file(passt.ei.PASST_CHECKPOINT_URL)) == passt.ei.pinned_passt_checkpoint()
    assert passt.served["count"] == 0


def test_the_pairs_load_reads_the_verified_checkpoint_alone(passt):
    """The pair's load runs under the models' lock: it fetches and hashes
    nothing, and refuses a checkpoint with no verdict or changed since it —
    hear21passt would fetch one of its own, unchecked."""
    with pytest.raises(OSError, match="fetch it first"):
        passt.ei.held_passt_checkpoint()
    passt.path.write_bytes(passt.good)
    with pytest.raises(OSError):                    # there, never checked
        passt.ei.held_passt_checkpoint()
    passt.ei.pinned_passt_checkpoint()
    assert passt.ei.held_passt_checkpoint() == passt.path and passt.served["count"] == 0
    passt.path.write_bytes(b"swapped since its verdict")
    with pytest.raises(OSError):
        passt.ei.held_passt_checkpoint()
    assert passt.served["count"] == 0


def test_a_verified_passt_checkpoint_is_not_hashed_again(passt, monkeypatch):
    passt.path.write_bytes(passt.good)
    passt.ei.pinned_passt_checkpoint()
    hashed = []
    real = passt.dump_common.sha256_file
    monkeypatch.setattr(passt.dump_common, "sha256_file", lambda p, *a: hashed.append(p) or real(p, *a))
    passt.ei.pinned_passt_checkpoint()
    assert hashed == [] and passt.served["count"] == 0


# -- MADLAD --------------------------------------------------------------------

@pytest.fixture
def madlad(tmp_path, monkeypatch):
    pytest.importorskip("transformers")
    import huggingface_hub
    import translation
    monkeypatch.setenv("HF_HOME", str(tmp_path / "hf"))
    converted, locked = [], []

    class Converter:
        def __init__(self, name, **kwargs):
            converted.append((name, kwargs.get("revision")))

        def load_model(self, model_class, name, **kwargs):
            locked.append(("load", _held(model_cache._factory_lock)))

        def convert(self, out, **kwargs):
            locked.append(("convert", _held(model_cache._factory_lock)))
            self.load_model(object, "source")
            Path(out).mkdir(parents=True)
            (Path(out) / "model.bin").write_bytes(b"")

    monkeypatch.setitem(sys.modules, "ctranslate2", types.SimpleNamespace())
    monkeypatch.setitem(sys.modules, "ctranslate2.converters",
                        types.SimpleNamespace(TransformersConverter=Converter))
    sys.modules["ctranslate2"].converters = sys.modules["ctranslate2.converters"]
    return types.SimpleNamespace(translation=translation, hub=huggingface_hub, tmp=tmp_path,
                                 converted=converted, locked=locked)


def _held(lock) -> bool:
    """Whether a thread holds `lock`: another cannot take it."""
    free = []

    def probe():
        if lock.acquire(blocking=False):
            lock.release()
            free.append(True)

    t = threading.Thread(target=probe)
    t.start()
    t.join()
    return not free


def test_the_prebuilt_translator_is_read_from_the_cache_alone_once_whole(madlad, monkeypatch):
    snapshot = madlad.tmp / "snapshot"
    snapshot.mkdir()
    for name in madlad.translation.CT2_FILES:
        (snapshot / name).write_bytes(b"")
    calls = []

    def download(repo, *, revision, local_files_only=False, **kw):
        calls.append(local_files_only)
        return str(snapshot)

    monkeypatch.setattr(madlad.hub, "snapshot_download", download)
    monkeypatch.setattr(madlad.hub, "hf_hub_download", lambda *a, **kw: pytest.fail("fetched"))
    assert madlad.translation.ensure_ct2_model() == snapshot
    assert calls == [True] and madlad.converted == []


def _partial(madlad, monkeypatch, fetch):
    """A cached snapshot of the prebuilt translator without its weights, and
    `fetch` answering for each file the cache lacks."""
    from huggingface_hub.errors import LocalEntryNotFoundError
    snapshot = madlad.tmp / "snapshot"
    snapshot.mkdir(exist_ok=True)
    for name in madlad.translation.CT2_FILES:
        if name != "model.bin":
            (snapshot / name).write_bytes(b"")
    source = madlad.tmp / "source-snapshot"

    def download(repo, *, revision, local_files_only=False, allow_patterns=None):
        if repo == madlad.translation.MODEL_ID:
            return str(source)
        if local_files_only:
            return str(snapshot)
        raise AssertionError("snapshot_download's answer is never taken for a fetch")

    def one_file(repo, name, *, revision):
        if (snapshot / name).exists():
            return str(snapshot / name)
        return fetch(repo, name)

    monkeypatch.setattr(madlad.hub, "snapshot_download", download)
    monkeypatch.setattr(madlad.hub, "hf_hub_download", one_file)
    return snapshot, source, LocalEntryNotFoundError


def test_a_network_that_failed_converts_nothing(madlad, monkeypatch):
    from huggingface_hub.errors import LocalEntryNotFoundError

    def offline(repo, name):
        raise LocalEntryNotFoundError("the Hub did not answer")

    _partial(madlad, monkeypatch, offline)
    with pytest.raises(LocalEntryNotFoundError):
        madlad.translation.ensure_ct2_model()
    assert madlad.converted == []


def test_a_fetched_file_completes_the_prebuilt_translator(madlad, monkeypatch):
    snapshot, _, _ = _partial(madlad, monkeypatch, lambda repo, name: (
        (madlad.tmp / "snapshot" / name).write_bytes(b"") or str(madlad.tmp / "snapshot" / name)))
    assert madlad.translation.ensure_ct2_model() == snapshot and madlad.converted == []


def test_a_prebuilt_translator_that_is_gone_is_converted_from_the_pinned_source(madlad, monkeypatch):
    """Its partial cache included: the repository gone, the conversion runs
    from the pinned source's own snapshot folder."""
    from huggingface_hub.errors import RepositoryNotFoundError

    def gone(repo, name):
        raise RepositoryNotFoundError("no such repository")

    _, source, _ = _partial(madlad, monkeypatch, gone)
    out = madlad.translation.ensure_ct2_model()
    assert (out / "model.bin").exists()
    assert madlad.converted == [(str(source), None)]
    # the source's load alone holds the models' lock, not the conversion's minutes (B-22)
    assert madlad.locked == [("convert", False), ("load", True)]


@pytest.mark.parametrize("which", ["prebuilt", "converted"])
def test_the_translators_tokenizer_comes_from_the_model_it_runs(madlad, monkeypatch, which):
    """The prebuilt snapshot holds its tokenizer whole; a local conversion has
    none, and takes the pinned source's."""
    t = madlad.translation
    model_dir = model_cache.ct2_model_dir() if which == "converted" else madlad.tmp / "snapshot"
    monkeypatch.setattr(t, "ensure_ct2_model", lambda: model_dir)
    loaded = []
    monkeypatch.setattr(t.AutoTokenizer, "from_pretrained",
                        lambda name, **kw: loaded.append((str(name), kw)) or object())
    monkeypatch.setattr(model_cache, "from_hub", lambda load, name, **kw: loaded.append(name))
    monkeypatch.setattr(model_cache, "fetch", lambda name: loaded.append(("fetched", name)))
    sys.modules["ctranslate2"].Translator = lambda *a, **kw: object()
    monkeypatch.setattr(t.QueryTranslator, "to_english", lambda self, text: text)
    t.QueryTranslator().load_model()
    assert loaded == ([("fetched", t.MODEL_ID), t.MODEL_ID] if which == "converted"
                      else [(str(model_dir), {"local_files_only": True})])


# -- the weights' view on Windows (CRASH-BGE-1, B-553) --------------------------------------------

@pytest.fixture
def windows(monkeypatch):
    """model_cache as on Windows; torch's own function, put back whatever the
    test did."""
    torch = pytest.importorskip("torch")
    assert "from_file" not in vars(torch.UntypedStorage)      # what the put-back leans on
    monkeypatch.setattr(model_cache, "sys", types.SimpleNamespace(platform="win32", modules=sys.modules))
    yield torch
    ours = "from_file" in vars(torch.UntypedStorage)
    if ours:
        del torch.UntypedStorage.from_file
    assert not ours, "torch's from_file was left replaced"


def _checkpoint(torch, folder: Path) -> dict:
    """The same weights as a .bin and as safetensors."""
    from safetensors.torch import save_file
    weights = {"embeddings.weight": torch.arange(4096, dtype=torch.float32).reshape(64, 64),
               "norm.bias": torch.ones(7)}
    torch.save(weights, folder / "pytorch_model.bin")
    save_file(weights, folder / "model.safetensors")
    return weights


def _protection(address: int) -> str:
    """What the kernel lets this process do with the page at `address`."""
    for line in open("/proc/self/maps"):
        span, may = line.split()[:2]
        low, high = (int(x, 16) for x in span.split("-"))
        if low <= address < high:
            return may
    raise AssertionError(f"{address:#x} is not mapped")


@pytest.mark.skipif(sys.platform != "linux", reason="reads /proc/self/maps")
@pytest.mark.parametrize("kind", ["bin", "safetensors"])
def test_on_windows_the_weights_are_a_read_only_view_of_their_file(hub, windows, kind):
    """Copy-on-write, Windows charges the whole view to its commit limit, and
    torch reads on from a view it was refused: an access violation. The names
    and the words of the loaders are the pinned torch's and safetensors'."""
    torch = windows
    hub.cache(BGE, model_cache.HUB_FILES[BGE])
    weights = _checkpoint(torch, hub.snapshot(BGE))

    def load(folder, **kw):
        if kind == "safetensors":
            from safetensors import safe_open
            with safe_open(f"{folder}/model.safetensors", framework="pt") as f:
                return {k: f.get_slice(k)[...] for k in f.keys()}
        return torch.load(f"{folder}/pytorch_model.bin", map_location="cpu", weights_only=True, mmap=True)

    loaded = model_cache.from_hub(load, BGE)
    import gc
    gc.collect()                                    # the view lives by its tensors alone
    assert {k: v.tolist() for k, v in loaded.items()} == {k: v.tolist() for k, v in weights.items()}
    assert {_protection(t.data_ptr())[:2] for t in loaded.values()} == {"r-"}


def test_torchs_own_function_is_back_after_a_load_that_ended_and_one_that_failed(hub, windows):
    torch = windows
    torchs_own = torch.UntypedStorage.from_file
    hub.cache(CLAP, model_cache.HUB_FILES[CLAP])
    seen = []
    model_cache.from_hub(lambda folder, **kw: seen.append(torch.UntypedStorage.from_file), CLAP)
    assert seen[0] is not torchs_own and torch.UntypedStorage.from_file == torchs_own

    def fails(folder, **kw):
        raise RuntimeError("a load cut half way")

    with pytest.raises(RuntimeError, match="half way"):
        model_cache.from_hub(fails, CLAP)
    assert torch.UntypedStorage.from_file == torchs_own


def test_a_view_that_is_refused_is_an_error_of_the_load(hub, windows, monkeypatch, tmp_path):
    """Not a tensor at an address of its own making: what the callers of a
    load report as a load that failed, and as memory where it was that."""
    import device
    torch = windows
    hub.cache(BGE, model_cache.HUB_FILES[BGE])
    _checkpoint(torch, hub.snapshot(BGE))

    def refused(*a, **kw):
        e = OSError(22, "The paging file is too small for this operation to complete")
        e.winerror = 1455
        raise e

    monkeypatch.setattr(model_cache.mmap, "mmap", refused)
    from transformers.modeling_utils import load_state_dict
    with pytest.raises(OSError) as raised:
        model_cache.from_hub(lambda folder, **kw: load_state_dict(f"{folder}/pytorch_model.bin"), BGE)
    assert "paging file is too small" in device.out_of_memory(raised.value)


def test_elsewhere_a_load_runs_on_torchs_own_function(hub):
    torch = pytest.importorskip("torch")
    if sys.platform == "win32":
        pytest.skip("Windows has the view")
    hub.cache(CLAP, model_cache.HUB_FILES[CLAP])
    seen = []
    model_cache.from_hub(lambda folder, **kw: seen.append("from_file" in vars(torch.UntypedStorage)), CLAP)
    assert seen == [False]


def test_the_view_is_written_against_the_pinned_torch():
    """A new pin: read MapAllocator.cpp's Windows branch and the callers of
    UntypedStorage.from_file in it first, then either the constant moves with
    the pin or the view goes (model_cache._weights_read_only says when)."""
    pins = [line for line in (REPO / "backend" / "requirements-ml.txt").read_text(encoding="utf-8").splitlines()
            if line.startswith("torch==")]
    assert [p.split(";")[0].strip() for p in pins] == [f"torch=={model_cache.READ_ONLY_VIEW_TORCH}"]
