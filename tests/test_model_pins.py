"""Every model loads at a pinned commit, from the cache alone: what its
loaders read at that commit is fetched first (backend/model_cache.py fetch,
HUB_FILES), outside the load lock, and the load reads the cache alone
(from_hub). The name of a model is its identity in the database and
on the network, so the commit is what that identity means; a model with no
pinned commit is not loaded. PaSST's checkpoint, fetched by URL outside the
Hub, is checked by its SHA-256 before anything reads it, where hear21passt
reads it; MADLAD's local conversion is taken only when the prebuilt model is
gone, never on a network that failed, and reads the pinned source's own
folder. Every file is held against the SHA-256 the release pins beside the
commit, once, before the first load reads it (POWER-CUT-1). On Windows a
load's weights are a read-only view of their file (CRASH-BGE-1)."""

import ast
import errno
import hashlib
import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO / "backend") not in sys.path:
    sys.path.insert(0, str(REPO / "backend"))

import model_cache  # noqa: E402

from desktop import config_manager, downloads  # noqa: E402
from tests.power_cut import Disk, zeros  # noqa: E402

CLAP = "laion/clap-htsat-unfused"
BGE = "BAAI/bge-m3"
EMPTY = hashlib.sha256(b"").hexdigest()
_GOOD_PATH = model_cache._good_path


@pytest.fixture(autouse=True)
def note(tmp_path, monkeypatch):
    """The note of the files found good: the test's own, and not read yet."""
    path = tmp_path / "node" / "models_checked.json"
    path.parent.mkdir()
    monkeypatch.setattr(model_cache, "_good_path", lambda: path)
    monkeypatch.setattr(model_cache, "_good", None)
    return path


@pytest.fixture
def hub(tmp_path, monkeypatch):
    """A Hugging Face cache of the test's own, and a Hub that records what it
    is asked for. Its files are empty, and pinned so."""
    monkeypatch.setattr(model_cache, "HUB_FILES",
                        {name: dict.fromkeys(files, EMPTY) for name, files in model_cache.HUB_FILES.items()})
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
    for pins in (*model_cache.HUB_FILES.values(), translation.CT2_FILES, translation.SOURCE_FILES):
        assert pins and all(re.fullmatch("[0-9a-f]{64}", digest) for digest in pins.values())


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


# -- a file is the one its pin names (POWER-CUT-1): the pinned client against a Hub of the test's own ----------------

WEIGHTS = bytes(range(256)) * 4000


class Hub:
    """huggingface.co as snapshot_download and hf_hub_download ask it: the
    model's list, a file's HEAD (its commit, its ETag — for one in LFS its
    SHA-256) and its GET, by Range too."""

    def __init__(self, files: dict):
        self.files, self.gets = files, []
        hub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_HEAD(self):
                self.answer(body=False)

            def do_GET(self):
                self.answer(body=True)

            def answer(self, body):
                if self.path.startswith("/api/models/"):
                    data, headers = json.dumps({
                        "id": CLAP, "sha": model_cache.HUB_REVISIONS[CLAP],
                        "siblings": [{"rfilename": name} for name in hub.files]}).encode(), {}
                else:
                    name = self.path.split("/resolve/", 1)[1].split("/", 1)[1]
                    data = hub.files[name]
                    etag = (model_cache.HUB_FILES[CLAP][name] if name.endswith(".bin")
                            else hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest())
                    headers = {"X-Repo-Commit": model_cache.HUB_REVISIONS[CLAP], "ETag": f'"{etag}"'}
                asked = self.headers.get("Range") if body else None
                start = int(asked.split("=")[1].rstrip("-")) if asked else 0
                if body and headers:
                    hub.gets.append((name, start))
                self.send_response(206 if start else 200)
                for key, value in headers.items():
                    self.send_header(key, value)
                if start:
                    self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
                self.send_header("Content-Length", str(len(data) - start))
                self.end_headers()
                if body:
                    self.wfile.write(data[start:])

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"


@pytest.fixture
def served(tmp_path, monkeypatch):
    """CLAP of two small files at a Hub of the test's own, and the cache the
    pinned client keeps of it."""
    pytest.importorskip("huggingface_hub")
    from huggingface_hub import constants
    files = {"config.json": b'{"model_type": "clap"}', "pytorch_model.bin": WEIGHTS}
    monkeypatch.setattr(model_cache, "HUB_FILES", {
        CLAP: {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}})
    hub = Hub(dict(files))
    monkeypatch.setattr(constants, "ENDPOINT", hub.url)
    monkeypatch.setattr("huggingface_hub.file_download.HUGGINGFACE_CO_URL_TEMPLATE",
                        hub.url + "/{repo_id}/resolve/{revision}/{filename}")
    monkeypatch.setattr(constants, "HF_HUB_CACHE", str(tmp_path / "hub"))
    monkeypatch.setattr(constants, "HF_HUB_DISABLE_IMPLICIT_TOKEN", True)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setattr(config_manager, "TAIL", 100_000)
    monkeypatch.setattr(config_manager, "_written_here", set())
    hub.repo = tmp_path / "hub" / f"models--{CLAP.replace('/', '--')}"
    hub.blob = hub.repo / "blobs" / model_cache.HUB_FILES[CLAP]["pytorch_model.bin"]
    hub.weights = hub.repo / "snapshots" / model_cache.HUB_REVISIONS[CLAP] / "pytorch_model.bin"
    hub.hashed = []
    real = downloads.sha256_of

    def sha256_of(path):
        assert not _held(model_cache._factory_lock)
        hub.hashed.append(Path(path).name)
        return real(path)
    monkeypatch.setattr(downloads, "sha256_of", sha256_of)
    yield hub
    hub.server.shutdown()


def _next_start(monkeypatch):
    monkeypatch.setattr(model_cache, "_good", None)
    monkeypatch.setattr(config_manager, "_written_here", set())


def _partial_with_a_hole(served, at: int, length: int) -> None:
    served.blob.parent.mkdir(parents=True)
    held = bytearray(WEIGHTS[:500_000])
    held[at:at + length] = bytes(length)
    served.blob.with_name(served.blob.name + ".incomplete").write_bytes(held)


def test_a_partial_a_power_cut_left_loses_its_tail_and_the_download_goes_on(served, monkeypatch):
    """The client goes on from a partial's length and asks for no more than
    the size: the zeros at its end stood in the weights, and the model
    answered nonsense or failed at every load (until 2026-12-29)."""
    _partial_with_a_hole(served, 410_000, 90_000)
    disk = Disk(monkeypatch)
    model_cache.fetch(CLAP)
    assert served.weights.read_bytes() == WEIGHTS
    assert ("pytorch_model.bin", 400_000) in served.gets and len(served.gets) == 2
    assert disk.unwritten(served.repo) == []            # what the note vouches for
    assert model_cache.from_hub(lambda folder, **kw: folder, CLAP) == str(served.weights.parent)


def test_a_file_that_is_not_the_pinned_one_is_brought_anew_once(served, caplog):
    _partial_with_a_hole(served, 100_000, 4096)         # deeper than the tail that goes
    model_cache.fetch(CLAP)
    assert served.weights.read_bytes() == WEIGHTS
    assert [start for name, start in served.gets if name == "pytorch_model.bin"] == [400_000, 0]
    assert "pytorch_model.bin of laion/clap-htsat-unfused is not the file this release pins" in caplog.text


def test_a_hub_that_serves_another_file_is_an_error_that_names_it(served):
    served.files["pytorch_model.bin"] = WEIGHTS[::-1]
    with pytest.raises(OSError, match="not the file this release pins, and was removed: pytorch_model.bin"):
        model_cache.fetch(CLAP)
    assert [name for name, _ in served.gets].count("pytorch_model.bin") == 2
    assert not served.weights.exists() and not served.blob.exists()
    with pytest.raises(OSError, match="fetch it first"):
        model_cache.from_hub(lambda folder, **kw: pytest.fail("loaded"), CLAP)
    served.files["pytorch_model.bin"] = WEIGHTS
    model_cache.fetch(CLAP)
    assert served.weights.read_bytes() == WEIGHTS


@pytest.mark.parametrize("cache", ["links", "moved", "copied"])
def test_a_cached_file_with_a_hole_is_found_at_the_next_start(served, monkeypatch, cache):
    """What an earlier release downloaded. On a Windows account that may make
    no links the client moves the blob into the snapshot, or copies one it
    held already: the wrong file is gone from both places, or the next would
    be made from the copy that stayed."""
    if cache != "links":
        monkeypatch.setattr("huggingface_hub.file_download.are_symlinks_supported", lambda folder=None: False)
    from huggingface_hub import snapshot_download
    snapshot_download(CLAP, revision=model_cache.HUB_REVISIONS[CLAP])
    if cache == "copied":
        shutil.copy2(served.weights, served.blob)
    assert (served.weights.is_symlink(), served.blob.exists()) == (cache == "links", cache != "moved")
    for path in {served.weights.resolve(), served.blob} if cache == "copied" else {served.weights.resolve()}:
        zeros(path, 70_000)
    served.gets.clear()
    model_cache.fetch(CLAP)
    assert served.weights.read_bytes() == WEIGHTS and served.gets == [("pytorch_model.bin", 0)]


def test_a_file_is_hashed_once_and_again_only_when_it_is_another(served, note, monkeypatch, caplog):
    """The note lies in the node's own folder: the cache is every program's."""
    model_cache.fetch(CLAP)
    assert sorted(served.hashed) == sorted(model_cache.HUB_FILES[CLAP]) and note.exists()
    kept = {p for p in served.repo.parent.rglob("*") if p.is_file() and ".locks" not in p.parts}
    assert {p.name for p in kept} - {"main", "CACHEDIR.TAG"} == {
        *model_cache.HUB_FILES[CLAP], *(p.name for p in served.blob.parent.iterdir())}
    model_cache.fetch(CLAP)
    _next_start(monkeypatch)
    model_cache.fetch(CLAP)
    assert len(served.hashed) == 2

    zeros(served.weights.resolve(), 10)
    _next_start(monkeypatch)
    served.hashed.clear()
    model_cache.fetch(CLAP)
    assert served.weights.read_bytes() == WEIGHTS and "config.json" not in served.hashed

    zeros(note)                                         # the note itself, cut
    _next_start(monkeypatch)
    served.hashed.clear()
    model_cache.fetch(CLAP)
    assert "does not read" in caplog.text and sorted(served.hashed) == sorted(model_cache.HUB_FILES[CLAP])


def test_a_note_that_cannot_be_written_holds_for_the_process(served, note, monkeypatch, caplog):
    monkeypatch.setattr(model_cache, "_good_path", lambda: note.parent / "no such folder" / note.name)
    model_cache.fetch(CLAP)
    model_cache.fetch(CLAP)
    assert "are not noted" in caplog.text and len(served.hashed) == 2


@pytest.mark.parametrize("refused", ["config.json", "pytorch_model.bin"])
def test_a_file_whose_flush_the_disk_refuses_is_good_and_not_noted(served, note, monkeypatch, caplog, refused):
    """A whole cache on a volume mounted read only: a Mac refuses the flush of
    a file there, and the model did not load, at any start."""
    from huggingface_hub import snapshot_download
    snapshot_download(CLAP, revision=model_cache.HUB_REVISIONS[CLAP])
    path, sync = served.weights.parent / refused, config_manager.sync_file

    def read_only(fd):
        if os.path.samestat(os.fstat(fd), path.stat()):
            raise OSError(errno.EROFS, "Read-only file system")
        sync(fd)
    monkeypatch.setattr(config_manager, "sync_file", read_only)
    model_cache.fetch(CLAP)
    model_cache.fetch(CLAP)
    assert "are not noted" in caplog.text and len(served.hashed) == 2
    [other] = set(model_cache.HUB_FILES[CLAP]) - {refused}
    assert [Path(p).name for p in json.loads(note.read_bytes())] == [other]
    _next_start(monkeypatch)
    model_cache.fetch(CLAP)
    assert served.hashed[2:] == [refused] and served.weights.read_bytes() == WEIGHTS


def test_a_wrong_file_takes_no_other_of_its_size_with_it(served):
    from huggingface_hub import snapshot_download
    snapshot_download(CLAP, revision=model_cache.HUB_REVISIONS[CLAP])
    other = served.blob.with_name("0" * 64)             # another commit's
    other.write_bytes(WEIGHTS[::-1])
    zeros(served.weights.resolve(), 70_000)
    model_cache.fetch(CLAP)
    assert served.weights.read_bytes() == WEIGHTS and other.read_bytes() == WEIGHTS[::-1]


def test_a_partial_another_program_is_at_is_left_to_it(served):
    from huggingface_hub.utils import WeakFileLock
    _partial_with_a_hole(served, 410_000, 90_000)
    partial = served.blob.with_name(served.blob.name + ".incomplete")
    lock = served.repo.parent / ".locks" / served.repo.name / f"{served.blob.name}.lock"
    lock.parent.mkdir(parents=True)
    with WeakFileLock(lock):
        model_cache._cut_partials(CLAP, [served.blob.name])
        assert partial.stat().st_size == 500_000
    model_cache._cut_partials(CLAP, [served.blob.name])
    assert partial.stat().st_size == 400_000


def test_the_note_is_in_the_nodes_own_folder(monkeypatch, tmp_path):
    import claude_code_runner
    from config import settings
    where = _GOOD_PATH
    monkeypatch.setattr(config_manager, "get_data_dir", lambda: tmp_path / "launcher")
    monkeypatch.setattr(settings, "data_dir", str(tmp_path / "docker"))
    for docker, folder in ((False, "launcher"), (True, "docker")):
        monkeypatch.setattr(claude_code_runner, "IN_DOCKER", docker)
        assert where() == tmp_path / folder / "models_checked.json"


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
def madlad(hub, tmp_path, monkeypatch):
    pytest.importorskip("transformers")
    import huggingface_hub
    import translation
    monkeypatch.setenv("HF_HOME", str(tmp_path / "hf"))
    for files in ("CT2_FILES", "SOURCE_FILES"):
        monkeypatch.setattr(translation, files, dict.fromkeys(getattr(translation, files), EMPTY))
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
    return types.SimpleNamespace(translation=translation, client=huggingface_hub, hub=hub, tmp=tmp_path,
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
    repo = madlad.translation.CT2_REPO
    madlad.hub.cache(repo, madlad.translation.CT2_FILES)
    monkeypatch.setattr(madlad.client, "hf_hub_download", lambda *a, **kw: pytest.fail("fetched"))
    assert madlad.translation.ensure_ct2_model() == madlad.hub.snapshot(repo)
    assert madlad.hub.asked == [] and madlad.converted == []


def _partial(madlad, monkeypatch, fetch):
    """A cached snapshot of the prebuilt translator without its weights, and
    `fetch` answering for each file the cache lacks: its folder."""
    repo = madlad.translation.CT2_REPO
    madlad.hub.cache(repo, [name for name in madlad.translation.CT2_FILES if name != "model.bin"])

    def one_file(asked, name, *, revision):
        assert (asked, name, revision) == (repo, "model.bin", model_cache.HUB_REVISIONS[repo])
        return fetch(asked, name)

    monkeypatch.setattr(madlad.client, "hf_hub_download", one_file)
    return madlad.hub.snapshot(repo)


def test_a_network_that_failed_converts_nothing(madlad, monkeypatch):
    from huggingface_hub.errors import LocalEntryNotFoundError

    def offline(repo, name):
        raise LocalEntryNotFoundError("the Hub did not answer")

    _partial(madlad, monkeypatch, offline)
    with pytest.raises(LocalEntryNotFoundError):
        madlad.translation.ensure_ct2_model()
    assert madlad.converted == []


def test_a_fetched_file_completes_the_prebuilt_translator(madlad, monkeypatch):
    snapshot = _partial(madlad, monkeypatch, lambda repo, name: madlad.hub.cache(repo, [name]))
    assert madlad.translation.ensure_ct2_model() == snapshot and madlad.converted == []


def test_a_prebuilt_translator_that_is_gone_is_converted_from_the_pinned_source(madlad, monkeypatch):
    """Its partial cache included: the repository gone, the conversion runs
    from the pinned source's own snapshot folder."""
    from huggingface_hub.errors import RepositoryNotFoundError

    def gone(repo, name):
        raise RepositoryNotFoundError("no such repository")

    _partial(madlad, monkeypatch, gone)
    out = madlad.translation.ensure_ct2_model()
    assert (out / "model.bin").exists()
    source, t = madlad.translation.MODEL_ID, madlad.translation
    assert madlad.converted == [(str(madlad.hub.snapshot(source)), None)]
    assert madlad.hub.asked == [(source, model_cache.HUB_REVISIONS[source],
                                 sorted([*model_cache.HUB_FILES[source], *t.SOURCE_FILES]))]
    # the source's load alone holds the models' lock, not the conversion's minutes (B-22)
    assert madlad.locked == [("convert", False), ("load", True)]


def test_a_prebuilt_translator_with_a_hole_brings_that_file_alone(madlad, monkeypatch):
    t = madlad.translation
    weights = madlad.hub.snapshot(t.CT2_REPO) / "model.bin"
    _partial(madlad, monkeypatch, lambda repo, name: weights.write_bytes(b""))
    weights.write_bytes(bytes(1000))
    assert t.ensure_ct2_model() == weights.parent
    assert weights.read_bytes() == b"" and madlad.converted == []


def test_a_conversion_is_on_the_disk_before_it_has_its_name(madlad, monkeypatch):
    """Its folder's name is all a later start asks of it."""
    from huggingface_hub.errors import RepositoryNotFoundError

    def gone(repo, name):
        raise RepositoryNotFoundError("no such repository")

    _partial(madlad, monkeypatch, gone)
    converter = sys.modules["ctranslate2.converters"].TransformersConverter
    convert = converter.convert

    def bigger(self, out, **kw):
        convert(self, out, **kw)
        (Path(out) / "model.bin").write_bytes(WEIGHTS)
    monkeypatch.setattr(converter, "convert", bigger)
    disk = Disk(monkeypatch)
    out = madlad.translation.ensure_ct2_model()
    assert (out / "model.bin").read_bytes() == WEIGHTS and disk.unwritten(out) == []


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


@pytest.fixture
def commit(monkeypatch):
    """Windows' commit limit, `left` MB of it free; every asking noted."""
    from desktop import machine_tier
    ns = types.SimpleNamespace(left=0, asked=[])

    def take(size):
        ns.asked.append(size // 1024 ** 2)
        if size > ns.left * 1024 ** 2:
            e = OSError(22, "The paging file is too small for this operation to complete")
            e.winerror = 1455
            raise e

    monkeypatch.setattr(machine_tier, "take_commit", take)
    return ns


def test_a_load_there_is_no_commit_for_fails_before_it_starts(hub, commit):
    """Asked before torch asks: after a refusal of its own, torch's allocator
    writes where it has nothing, and the process ends (B-553)."""
    import device
    hub.cache(CLAP, model_cache.HUB_FILES[CLAP])
    loads = []
    needed = commit.left = model_cache.LOAD_COMMIT_MB["clap"]
    assert model_cache.from_hub(lambda folder, **kw: loads.append(folder) or "model", CLAP) == "model"
    commit.left -= 1
    with pytest.raises(MemoryError, match=CLAP) as raised:
        model_cache.from_hub(lambda folder, **kw: loads.append(folder), CLAP)
    assert len(loads) == 1 and commit.asked == [needed, needed]
    assert device.out_of_memory(raised.value) == str(raised.value)


@pytest.fixture(autouse=True)
def roomy(monkeypatch):
    """What this machine has left is no matter to a stand-in's load."""
    analysis_pace = pytest.importorskip("analysis_pace")
    monkeypatch.setattr(analysis_pace, "grantable_memory_gb", lambda: 64.0)


@pytest.fixture
def linux_with(roomy, monkeypatch):
    """A Linux machine with so many MB left to give."""
    import analysis_pace
    monkeypatch.setattr(model_cache.sys, "platform", "linux")
    room = types.SimpleNamespace(left=0)
    monkeypatch.setattr(analysis_pace, "grantable_memory_gb", lambda: room.left * 1024 ** 2 / 1e9)
    return room


def test_on_linux_a_load_asks_whether_the_machine_has_its_memory(hub, commit, linux_with):
    """Linux promises more than it has and ends the process that touches what
    is not there. The passes set nothing aside for a search's encoder, so its
    load asks for its own room (H1 of PRECHECK-1)."""
    import device
    commit.left = 1 << 20
    hub.cache(BGE, model_cache.HUB_FILES[BGE])
    loads = []
    linux_with.left = model_cache.LOAD_ROOM_MB["text"] + 1
    assert model_cache.from_hub(lambda folder, **kw: loads.append(folder) or "model", BGE) == "model"
    linux_with.left -= 2
    with pytest.raises(MemoryError, match="BGE-M3") as raised:
        model_cache.from_hub(lambda folder, **kw: loads.append(folder), BGE)
    assert len(loads) == 1 and device.out_of_memory(raised.value)


def test_the_translator_asks_for_its_room_before_its_weights(tmp_path, monkeypatch, linux_with):
    translation = pytest.importorskip("translation")
    ctranslate2 = pytest.importorskip("ctranslate2")
    built = []
    monkeypatch.setattr(ctranslate2, "Translator", lambda *a, **kw: built.append(a))
    monkeypatch.setattr(translation, "ensure_ct2_model", lambda: tmp_path)
    monkeypatch.setattr(translation.AutoTokenizer, "from_pretrained", lambda *a, **kw: "tokenizer")
    monkeypatch.setattr(translation.QueryTranslator, "to_english", lambda self, text: text)
    monkeypatch.setattr(model_cache, "after_load", lambda model: None)
    linux_with.left = model_cache.LOAD_ROOM_MB["translate"] - 1
    with pytest.raises(MemoryError, match="MADLAD"):
        translation.QueryTranslator().load_model()
    assert built == []
    linux_with.left += 2
    translation.QueryTranslator().load_model()
    assert len(built) == 1


@pytest.mark.parametrize("owners, stands", [(None, "0"), ("1", "1")])
def test_the_translators_weights_are_not_packed(tmp_path, owners, stands):
    """Packed for MKL, they promise Windows 9.6 GB for a 2.75 GB model
    (COMMIT-1). The library reads the variable by the C runtime's getenv, once
    a process: it stands there before the library's import, and a value of the
    owner's is left."""
    pytest.importorskip("transformers")
    (tmp_path / "ctranslate2.py").write_text(
        "import ctypes, sys\n"
        "getenv = ctypes.CDLL('ucrtbase' if sys.platform == 'win32' else None).getenv\n"
        "getenv.restype = ctypes.c_char_p\n"
        "sys.exit('packed=' + (getenv(b'CT2_PACKED_GEMM') or b'unset').decode())\n")
    env = {k: v for k, v in os.environ.items() if k != "CT2_PACKED_GEMM"}
    if owners is not None:
        env["CT2_PACKED_GEMM"] = owners
    out = subprocess.run(
        [sys.executable, "-c", "import sys; sys.path[:0] = sys.argv[1:]; import translation; "
                               "translation.QueryTranslator().load_model()", str(tmp_path), str(REPO / "backend")],
        env=env, cwd=REPO, capture_output=True, text=True, timeout=120)
    assert out.stderr.strip().splitlines()[-1:] == [f"packed={stands}"], out.stderr[-2000:]


def test_the_translators_module_alone_imports_its_library():
    """What sets the variable is what imports the library: an import from
    elsewhere could load a model first, packed."""
    importers = set()
    for top in ("backend", "desktop", "mcp", "scripts"):
        for path in (REPO / top).rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_bytes())):
                names = ([a.name for a in node.names] if isinstance(node, ast.Import)
                         else [node.module or ""] if isinstance(node, ast.ImportFrom) else [])
                if any(n.partition(".")[0] == "ctranslate2" for n in names):
                    importers.add(path.relative_to(REPO).as_posix())
    assert importers == {"backend/translation.py"}


def test_a_searchs_load_refused_for_memory_is_said_and_ends_nothing(hub, commit, linux_with, monkeypatch):
    """The page hears `models` once the load is over and finds the encoder
    neither loaded nor on its way: "could not be loaded on this node now"
    (app-shell.js rerunWarmedDiscovery). The next search tries again."""
    hub.cache(BGE, model_cache.HUB_FILES[BGE])
    commit.left = 1 << 20
    linux_with.left = 100
    monkeypatch.setitem(model_cache.LOADERS, "enrichment",
                        lambda: model_cache.from_hub(lambda folder, **kw: "encoder", BGE))
    over = threading.Event()
    states = []

    def heard():
        states.append((model_cache.is_loaded("enrichment"), model_cache.is_loading("enrichment")))
        if not states[-1][1]:
            over.set()
    monkeypatch.setattr(model_cache, "_listeners", [heard])
    model_cache.kick_load("enrichment")
    assert over.wait(10) and states[-1] == (False, False)
    linux_with.left = 4000
    over.clear()
    try:
        model_cache.kick_load("enrichment")
        assert over.wait(10) and states[-1] == (True, False)
    finally:
        with model_cache._lock:
            model_cache._cache.pop("enrichment", None)


def test_every_checkpoint_torch_loads_has_its_figures_and_the_translator_none(hub, commit):
    """The translator's weights are CTranslate2's, whose refusal is an error
    of its own; what comes through from_hub is its tokenizer."""
    weights = {name for name, files in model_cache.HUB_FILES.items()
               if {"pytorch_model.bin", "model.safetensors"} & set(files)}
    assert weights == set(model_cache._CHECKPOINTS)
    assert set(model_cache._CHECKPOINTS.values()) == set(model_cache.LOAD_COMMIT_MB) == set(
        model_cache.FORWARD_COMMIT_MB)
    assert set(model_cache.LOAD_ROOM_MB) == set(model_cache.MODELS)
    madlad = "google/madlad400-3b-mt"
    hub.cache(madlad, model_cache.HUB_FILES[madlad])
    assert model_cache.from_hub(lambda folder, **kw: "tokenizer", madlad) == "tokenizer"
    assert commit.asked == []


def test_a_forward_on_a_processor_is_asked_for_and_one_on_a_card_is_not(commit):
    commit.left = 1022
    model_cache.commit_for_forward("clap", "cpu", 12)
    with pytest.raises(MemoryError, match="a forward of CLAP"):
        model_cache.commit_for_forward("clap", "cpu", 13)
    assert commit.asked == [1022, 1078]
    commit.left = 0
    for device in ("cuda", "mps"):
        model_cache.commit_for_forward("clap", device, 24)
    assert len(commit.asked) == 2


def test_the_texts_windows_will_not_commit_for_go_one_at_a_time_and_a_full_machine_ends_the_pass(
        commit, monkeypatch):
    """The ladder of a full device (text_embedder._encode_on) runs on the
    asking's refusal: the encoder is never run where its forward was refused
    — that ladder, run after a refusal of torch's own, ended the process."""
    text_embedder = pytest.importorskip("text_embedder")
    np = pytest.importorskip("numpy")
    import torch
    monkeypatch.setattr(text_embedder, "_one_at_a_time", set())
    runs = []

    def preprocess(texts):
        mask = torch.zeros(len(texts), 2000, dtype=torch.long)
        for row, text in enumerate(texts):
            mask[row, :len(text.split()) + 2] = 1
        return {"attention_mask": mask}

    def encode(texts, batch_size, **kw):
        runs.append(len(texts))
        return np.zeros((len(texts), 1024), dtype=np.float32)

    model = types.SimpleNamespace(preprocess=preprocess, encode=encode)
    texts = [" ".join(["word"] * 998)] * 8
    commit.left = 250 + 560                          # a batch of 8 x 1 000 tokens, to the MB
    vectors, left_out = text_embedder.encode(model, texts, batch_size=16, device="cpu")
    assert runs == [8] and not left_out and commit.asked == [810]

    commit.asked.clear()                            # a run is padded to its longest text
    text_embedder.encode(model, [" ".join(["word"] * n) for n in (798, 998)], batch_size=16, device="cpu")
    assert commit.asked == [250 + 140]

    commit.left = 400
    runs.clear()
    vectors, left_out = text_embedder.encode(model, texts, batch_size=16, device="cpu")
    assert runs == [1] * 8 and not left_out and all(v is not None for v in vectors)

    commit.left = 300                               # no such text alone, a text of a few tokens
    runs.clear()
    vectors, left_out = text_embedder.encode(model, texts[:2], batch_size=16, device="cpu")
    assert runs == [1, 1] and left_out == {0, 1}     # the canary's, after each

    commit.left = 100
    runs.clear()
    with pytest.raises(text_embedder.OutOfMemory, match="on cpu: Windows has no 250 MB"):
        text_embedder.encode(model, texts, batch_size=16, device="cpu")
    assert runs == []


def test_a_track_windows_will_not_commit_for_goes_one_window_at_a_time(commit, monkeypatch):
    """CLAP's ladder and the tagger's, on the asking's refusal: no forward
    runs that was refused."""
    np = pytest.importorskip("numpy")
    embeddings = pytest.importorskip("embeddings")
    import torch
    from ensemble_instruments import InstrumentEnsembleTagger
    runs = []

    class Clap:
        dtype = torch.float32

        def __call__(self, audio, **kw):
            return {"input_features": torch.zeros(len(audio), 1)}

        def get_audio_features(self, input_features):
            runs.append(len(input_features))
            return torch.ones(len(input_features), 512)

    generator = embeddings.AudioEmbeddingGenerator(model_name="clap", device="cpu")
    monkeypatch.setattr(generator, "clap", lambda: (Clap(), Clap()))
    windows = [np.zeros(480000, dtype=np.float32)] * 12
    commit.left = 500
    assert generator._generate_batch_embeddings(windows).shape == (12, 512) and runs == [1] * 12
    commit.left, runs[:] = 100, []
    with pytest.raises(embeddings.DeviceFull, match="Windows has no 406 MB"):
        generator._generate_batch_embeddings(windows)
    with pytest.raises(MemoryError, match="Windows has no 350 MB"):
        generator.text_to_embedding("slow piano")
    assert runs == []

    tagger = InstrumentEnsembleTagger(device="cpu")
    tagger.ast = tagger.passt = object()
    monkeypatch.setattr(tagger, "_ast_probs", lambda wins: runs.append(len(wins)) or np.zeros((len(wins), 1)))
    monkeypatch.setattr(tagger, "_passt_probs", lambda wins: np.zeros((len(wins), 1)))
    audio = np.zeros(48000 * 120, dtype=np.float32)
    commit.left = 700
    with pytest.raises(MemoryError, match=r"a forward of AST\+PaSST"):
        tagger.tag_full_track(audio)
    assert runs == []
    assert tagger.tag_full_track(audio, batch_size=1) == {} and set(runs) == {1}


@pytest.mark.skipif(sys.platform == "win32", reason="Windows keeps a commit limit")
def test_a_system_that_promises_more_than_it_has_is_asked_nothing():
    from desktop import machine_tier
    machine_tier.take_commit(1 << 50)
