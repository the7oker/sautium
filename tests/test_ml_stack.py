"""A launcher's model stack in the background (backend/ml_stack.py,
FIRST-RUN-1 stage 2): priced against the disk before anything is written;
downloaded while HQPlayer plays, unpacked and checked only at a pause; laid
into its folder wheel by wheel, a wheel a break cut short laid again whole;
the pointer written by a file's replace only once the check passed — never
on a failed one —; a CUDA build the driver refuses replaced by the
processor's and said; nothing started where the owner's switch is off; and
what a run leaves cleared at the next start. Real pip unpacks tiny wheels;
the lock, the fetch and the check stand in for the platform's."""

import errno
import hashlib
import sys
import threading
import time
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parent.parent
BACKEND = REPO / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import ml_stack  # noqa: E402
from desktop import downloads, locks, python_env  # noqa: E402
from desktop.p2p import load_meter  # noqa: E402
from tests.power_cut import Disk, wheel, zeros  # noqa: E402

WAIT = 30.0


def _until(pred, timeout=WAIT) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return False


def _entry(path: Path, name: str, version: str, top: tuple) -> locks.Entry:
    data = path.read_bytes()
    return locks.Entry(name, version, "ml", path.name, f"https://wheels.example/{path.name}",
                       hashlib.sha256(data).hexdigest(), len(data), len(data) * 4, top, ())


class Stand:
    def __init__(self, tmp_path, monkeypatch):
        self.tmp = tmp_path
        self.source = tmp_path / "source"
        self.source.mkdir()
        self.site = tmp_path / "site"
        self.site.mkdir()
        alpha = wheel(self.source, "alpha", "1.0", {"alpha/__init__.py": "A = 1\n"})
        beta = wheel(self.source, "beta", "2.0", {"beta/__init__.py": "B = 2\n", "beta/data.txt": "x" * 50})
        gamma = wheel(self.source, "gamma", "3.0", {"gamma.py": "G = 3\n"})
        self.lock = {
            "v-cuda": [_entry(alpha, "alpha", "1.0", ("alpha",)), _entry(beta, "beta", "2.0", ("beta",))],
            "v-cpu": [_entry(alpha, "alpha", "1.0", ("alpha",)), _entry(gamma, "gamma", "3.0", ("gamma.py",))],
        }
        self.variant = "v-cuda"
        self.free = 10 ** 12
        self.switch = True
        self.models = "absent"
        self.fetched = []                       # (filenames, whether the music played then)
        self.answers = {}                       # variant -> the check's answer, or a Failed
        self.attached = []
        self.told = []
        self.music = load_meter.Listening()
        self.driver = "456.71"
        monkeypatch.setattr(load_meter, "listening", self.music)
        monkeypatch.setattr(python_env, "ml_dir", lambda: tmp_path / "ml")
        self.hub = tmp_path / "hub"                 # the Hugging Face cache: empty
        monkeypatch.setenv("HF_HUB_CACHE", str(self.hub))
        monkeypatch.setattr(ml_stack, "applies", lambda: True)
        monkeypatch.setattr(ml_stack, "_tell", lambda: self.told.append(dict(ml_stack._state)))
        monkeypatch.setattr(ml_stack, "_site", lambda: self.site)
        monkeypatch.setattr(ml_stack, "_variant", lambda: self.variant)
        monkeypatch.setattr(ml_stack, "_nvidia_driver", lambda: self.driver)
        monkeypatch.setattr(ml_stack, "_has_stack", lambda: self.models != "absent")
        monkeypatch.setattr(ml_stack, "attach", self.attach)
        # The folder the stack this process holds came from (the site's: a
        # launcher from before the split), never the test process's own torch
        self.runs_from = None
        monkeypatch.setattr(ml_stack, "_held_elsewhere", lambda folder: [] if folder is None or self.runs_from
                            in (None, folder) else ["torch"])
        monkeypatch.setattr(ml_stack, "_ml_said", None)
        monkeypatch.setattr(ml_stack, "_check", self.check)
        monkeypatch.setattr(ml_stack, "_state", {"phase": "idle"})
        monkeypatch.setattr(ml_stack, "_machine_cache", {"bytes": 1})
        monkeypatch.setattr(ml_stack, "_thread", None)
        monkeypatch.setattr(ml_stack, "_prewarm_thread", None)
        monkeypatch.setattr(ml_stack, "_closed", False)
        monkeypatch.setattr(ml_stack, "_unreached", False)
        monkeypatch.setattr(ml_stack, "_words", 0)
        monkeypatch.setattr(ml_stack.shutil, "disk_usage", lambda p: SimpleNamespace(free=self.free))
        monkeypatch.setattr(locks, "load", lambda v: {"packages": [
            dict(e._asdict(), top_level=list(e.top_level), pth=list(e.pth)) for e in self.lock[v]]})
        monkeypatch.setattr(locks, "ml_variant", lambda cuda: "v-cuda" if cuda else "v-cpu")
        import hardware_profile
        monkeypatch.setattr(hardware_profile, "models_switch", lambda: self.switch)
        monkeypatch.setattr(hardware_profile, "resolve", lambda: SimpleNamespace(
            models=self.models, ml_available=self.models == "on"))
        self.prewarmed = []
        import model_cache
        monkeypatch.setattr(model_cache, "kept", lambda: True)
        monkeypatch.setattr(model_cache, "prewarm", lambda keys, stop=None: self.prewarmed.append(
            (list(keys), self.music.active)))
        from desktop import utils
        monkeypatch.setattr(utils, "detect_hardware_profile", lambda: SimpleNamespace(name="standard"))

        def fetch_wheels(items, folder, progress=None, stop=None, workers=4):
            # as downloads.fetch_wheels: a wheel already in place is not fetched again
            folder.mkdir(parents=True, exist_ok=True)
            got = [e for e in items if not (folder / e.filename).exists()
                   or (folder / e.filename).stat().st_size != e.size]
            self.fetched.append(([e.filename for e in got], self.music.active))
            for e in got:
                (folder / e.filename).write_bytes((self.source / e.filename).read_bytes())
            return [folder / e.filename for e in items]

        monkeypatch.setattr(downloads, "fetch_wheels", fetch_wheels)
        ml_stack._stop.clear()
        # as the start asks them (_machine)
        ml_stack._machine_cache.update(driver=self.driver, tier="standard")

    def attach(self, folder):
        """As ml_stack.attach: the profile it resolves (the owner's switch
        read again), the stack this process then holds."""
        self.attached.append(folder)
        self.models = "on" if self.switch else "off"
        if folder is not None and self.switch:
            self.runs_from = folder
        return SimpleNamespace(ml_available=self.switch, models=self.models, prewarm_keys=("clap", "bge_m3"))

    def check(self, folder, variant):
        answer = self.answers.get(variant, {"torch": "2.12.0", "cuda": True})
        if isinstance(answer, Exception):
            raise answer
        return answer

    def run(self):
        assert ml_stack.start()
        ml_stack.join()
        return ml_stack.state()

    def folder(self, variant):
        return self.tmp / "ml" / locks.stack_name(self.lock[variant])


@pytest.fixture
def stand(tmp_path, monkeypatch):
    s = Stand(tmp_path, monkeypatch)
    yield s
    ml_stack.stop()
    ml_stack.join()


def test_a_disk_too_small_is_said_with_its_numbers_and_nothing_is_written(stand):
    stand.free = 1_000
    state = stand.run()
    assert state["phase"] == "failed" and state["failure"]["kind"] == "disk"
    entries = stand.lock["v-cuda"]
    # the wheels, what they unpack to, the standard tier's pre-warm set and the margin
    assert state["failure"]["need"] == (sum(e.size + e.unpacked for e in entries)
                                        + locks.prewarm_bytes("standard") + ml_stack.MARGIN_BYTES)
    assert state["failure"]["free"] == 1_000
    assert stand.fetched == [] and not (stand.tmp / "ml" / "wheels").exists()
    assert not (stand.tmp / "ml" / "state.json").exists()
    assert not (stand.site / python_env.ML_PTH).exists()


def test_the_stack_is_laid_in_its_folder_checked_pointed_at_and_attached(stand, monkeypatch):
    import os
    replaced = []
    real_replace = os.replace

    def spy(src, dst):
        replaced.append((Path(src).name, Path(dst).name))
        return real_replace(src, dst)

    monkeypatch.setattr(python_env.os, "replace", spy)
    state = stand.run()
    folder = stand.folder("v-cuda")
    assert state["phase"] == "done" and state["attached"] is True
    assert (folder / "alpha" / "__init__.py").read_text() == "A = 1\n"
    assert (folder / "beta" / "data.txt").read_text() == "x" * 50
    assert (folder / "beta-2.0.dist-info" / "METADATA").exists()
    assert (stand.site / python_env.ML_PTH).read_text(encoding="utf-8").strip() == str(folder)
    # the pointer by a file's replace, never written in place
    assert python_env.ML_PTH in [dst for _, dst in replaced]
    assert python_env.ml_state()["ready"] == folder.name and "building" not in python_env.ml_state()
    assert stand.attached == [folder]
    assert not (stand.tmp / "ml" / "tmp").exists()


def test_a_process_that_runs_a_stack_takes_the_new_one_at_its_next_start(stand):
    stand.models = "on"                             # a launcher from before the split
    stand.runs_from = stand.site
    state = stand.run()
    assert state["phase"] == "done" and state["attached"] is False and stand.attached == []
    assert (stand.site / python_env.ML_PTH).exists()


def test_a_failed_check_leaves_no_pointer_and_says_its_line(stand):
    stand.answers["v-cuda"] = ml_stack.Failed({"kind": "check", "detail": "ImportError: DLL load failed"})
    state = stand.run()
    assert state["phase"] == "failed" and state["failure"]["detail"] == "ImportError: DLL load failed"
    assert not (stand.site / python_env.ML_PTH).exists()
    assert "ready" not in python_env.ml_state() and stand.attached == []
    # the verified wheels stay for the next try
    assert sorted(p.name for p in (stand.tmp / "ml" / "wheels").iterdir()) == sorted(
        e.filename for e in stand.lock["v-cuda"])


def test_a_wheel_a_break_cut_short_is_laid_again_whole_and_the_laid_one_is_not(stand, monkeypatch):
    folder = stand.folder("v-cuda")
    (folder / "alpha").mkdir(parents=True)
    (folder / "alpha" / "__init__.py").write_text("A = 1\n")
    (folder / "beta").mkdir()
    (folder / "beta" / "__init__.py").write_text("half")              # beta's unpack broke off
    alpha = stand.lock["v-cuda"][0]
    python_env.write_ml_state({"building": folder.name, "variant": "v-cuda", "laid": [alpha.filename]})
    laid = []
    real = ml_stack._run_tool

    def run_tool(args, timeout):
        if "--target" in args:
            laid.append(Path(args[-1]).name)
        return real(args, timeout)

    monkeypatch.setattr(ml_stack, "_run_tool", run_tool)
    state = stand.run()
    assert state["phase"] == "done"
    assert laid == [stand.lock["v-cuda"][1].filename]
    assert stand.fetched[0][0] == [stand.lock["v-cuda"][1].filename]       # nor fetched again
    assert (folder / "beta" / "__init__.py").read_text() == "B = 2\n"


def test_each_wheel_gets_the_folders_access_before_it_is_moved_in(stand, monkeypatch):
    """On Windows pip leaves a wheel its owner's alone, the Administrators'
    after a start as administrator: no ordinary start could import it (B-714)."""
    opened = []
    monkeypatch.setattr(ml_stack, "_open_to_the_account",
                        lambda laid: opened.append(sorted(p.name for p in laid.iterdir() if "." not in p.name)))
    assert stand.run()["phase"] == "done"
    assert opened == [["alpha"], ["beta"]]


@pytest.mark.parametrize("platform, code", [("win32", 0), ("win32", 5), ("linux", 0)])
def test_the_access_is_windows_own_word(monkeypatch, caplog, platform, code):
    ran = []
    monkeypatch.setattr(ml_stack, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(ml_stack, "subprocess", SimpleNamespace(
        CREATE_NO_WINDOW=1, run=lambda cmd, **how: ran.append(cmd) or SimpleNamespace(returncode=code)))
    ml_stack._open_to_the_account(Path("ml/tmp"))
    assert ran == ([["icacls", str(Path("ml/tmp")), "/reset", "/T", "/C", "/Q"]] if platform == "win32" else [])
    assert ("may not read the packages" in caplog.text) == bool(code)       # said, and the install goes on


def test_the_download_goes_on_while_hqplayer_plays_and_the_unpack_waits_for_a_pause(stand):
    stand.music.set(True)
    assert ml_stack.start()
    assert _until(lambda: ml_stack.state()["phase"] == "waiting")
    assert stand.fetched and stand.fetched[0][1] is True                  # fetched while it played
    assert not stand.folder("v-cuda").exists()
    assert any(t.get("phase") == "waiting" for t in stand.told)
    stand.music.set(False)
    ml_stack.join()
    assert ml_stack.state()["phase"] == "done" and stand.attached


def test_the_check_waits_for_a_pause_too(stand, monkeypatch):
    checked = []
    monkeypatch.setattr(ml_stack, "_check", lambda folder, variant: checked.append(stand.music.active)
                        or {"torch": "2.12.0", "cuda": True})
    real_merge = ml_stack._merge
    wheels = len(stand.lock["v-cuda"])

    def merge(src, dst):
        real_merge(src, dst)
        if len(python_env.ml_state().get("laid", ())) == wheels - 1:
            stand.music.set(True)                       # the music starts as the last wheel lands

    monkeypatch.setattr(ml_stack, "_merge", merge)
    assert ml_stack.start()
    assert _until(lambda: ml_stack.state()["phase"] == "waiting")
    assert checked == []
    stand.music.set(False)
    ml_stack.join()
    assert checked == [False]


def test_a_cuda_build_the_driver_refuses_is_replaced_by_the_processors_and_said(stand):
    stand.answers["v-cuda"] = {"torch": "2.12.0+cu126", "cuda": False}
    assert ml_stack.state()["tier"] == "standard"
    state = stand.run()
    assert state["phase"] == "done" and state["cuda_refused"] is True
    assert state["tier"] == "lite"                 # a machine without its GPU's build is lite
    assert python_env.ml_state()["cuda_refused"] == "456.71"
    cpu = stand.folder("v-cpu")
    assert (stand.site / python_env.ML_PTH).read_text(encoding="utf-8").strip() == str(cpu)
    assert (cpu / "gamma.py").exists() and stand.attached == [cpu]
    # the wheel both builds share is not fetched again; the refused build is gone at once
    assert stand.fetched[1][0] == [stand.lock["v-cpu"][1].filename]
    assert not stand.folder("v-cuda").exists()
    assert sorted(p.name for p in (stand.tmp / "ml" / "wheels").iterdir()) == sorted(
        e.filename for e in stand.lock["v-cpu"])


def test_a_new_drivers_refused_cuda_build_falls_back_to_the_processors_build_it_runs(stand, monkeypatch):
    """The processor's build runs, a new driver brings the CUDA build back,
    and its check refuses again: the folder this process runs from passed
    its check already, and is never laid into again (Windows refuses to
    replace a library a process has loaded)."""
    stand.answers["v-cuda"] = {"torch": "2.12.0+cu126", "cuda": False}
    stand.run()
    cpu = stand.folder("v-cpu")
    stand.models = "on"                            # the processor's build attached
    stand.driver = "580.12"                        # a new driver: the CUDA build is tried again
    ml_stack._machine_cache.clear()                # read at the next start
    merged = []
    real_merge = ml_stack._merge
    monkeypatch.setattr(ml_stack, "_merge", lambda src, dst: merged.append(dst) or real_merge(src, dst))
    state = stand.run()
    assert state["phase"] == "idle" and python_env.ml_state()["ready"] == cpu.name
    assert state["cuda_refused"] is True
    assert python_env.ml_state()["cuda_refused"] == "580.12"
    assert cpu not in merged and not stand.folder("v-cuda").exists()


def test_a_failure_no_step_names_is_said_with_try_again_never_left_installing(stand):
    stand.answers["v-cuda"] = PermissionError(5, "Access is denied", "c10.dll")
    state = stand.run()
    assert state["phase"] == "failed" and state["failure"]["kind"] == "error"
    assert state["failure"]["detail"].startswith("PermissionError: ")
    assert not (stand.site / python_env.ML_PTH).exists()
    stand.answers.pop("v-cuda")
    assert ml_stack.try_again()
    ml_stack.join()
    assert ml_stack.state()["phase"] == "done"


def test_a_gpu_that_answers_and_cannot_run_the_cuda_build_gets_the_processors_and_its_reason(stand):
    stand.answers["v-cuda"] = {"torch": "2.12.0+cu126", "cuda": False,
                               "cuda_error": "RuntimeError: CUDA error: no kernel image is available"}
    state = stand.run()
    assert state["phase"] == "done" and state["cuda_refused"] is True
    assert state["cuda_refused_detail"] == "RuntimeError: CUDA error: no kernel image is available"
    assert stand.attached == [stand.folder("v-cpu")]


def test_a_stack_ready_and_not_taken_is_attached_at_the_next_turn_on(stand, monkeypatch):
    """The owner turned the models off while the attach waited for a pause:
    the folder passed its check, and turning them on again takes it — never
    a "nothing to do" for a process that runs without it."""
    def check(folder, variant):
        stand.music.set(True)                      # the music starts with the check
        return {"torch": "2.12.0", "cuda": True}

    monkeypatch.setattr(ml_stack, "_check", check)
    assert ml_stack.start()
    assert _until(lambda: ml_stack.state()["phase"] == "waiting")
    ml_stack.stop()                                # the switch off
    ml_stack.join()
    assert python_env.ml_state()["ready"] == stand.folder("v-cuda").name and stand.attached == []
    stand.music.set(False)
    fetched = len(stand.fetched)
    assert ml_stack.start()                        # the switch on
    ml_stack.join()
    assert stand.attached == [stand.folder("v-cuda")] and len(stand.fetched) == fetched
    assert ml_stack.state()["phase"] == "done"


def test_a_stack_this_process_can_import_is_taken_at_once_when_the_switch_turns_on(stand):
    stand.models = "off"                           # the switch was off at this process's start
    state = stand.run()
    assert stand.attached == [None] and stand.fetched == []
    assert (state["phase"], state["attached"]) == ("done", True)


def test_the_pre_warm_after_the_attach_waits_for_a_pause_and_says_no_install(stand, monkeypatch):
    real_attach = stand.attach

    def attach(folder):
        stand.music.set(True)                      # the music starts as the stack is taken
        return real_attach(folder)

    monkeypatch.setattr(ml_stack, "attach", attach)
    assert ml_stack.start()
    assert _until(lambda: stand.attached)
    threading.Event().wait(0.2)
    assert stand.prewarmed == [] and ml_stack.state()["phase"] == "done"
    stand.music.set(False)
    ml_stack.join()
    assert stand.prewarmed == [(["clap", "bge_m3"], False)]


def test_a_stack_this_process_refuses_to_import_is_said_and_tried_again(stand, monkeypatch):
    """The check's own process passed, and this one cannot import the stack
    (a paging file too small for the CUDA libraries): said as the check's
    failure, and Try again attaches the folder that is there."""
    failures = [ml_stack.Failed({"kind": "check", "detail": "OSError: [WinError 1455] The paging file is too small"})]
    real_attach = stand.attach

    def attach(folder):
        if failures:
            raise failures.pop()
        return real_attach(folder)

    monkeypatch.setattr(ml_stack, "attach", attach)
    state = stand.run()
    assert state["phase"] == "failed" and "WinError 1455" in state["failure"]["detail"]
    assert ml_stack.try_again()
    ml_stack.join()
    assert ml_stack.state()["phase"] == "done" and stand.attached == [stand.folder("v-cuda")]
    assert len(stand.fetched) == 1                 # the folder that passed its check, not built again


def test_no_stage_two_begins_once_the_node_closes(stand):
    """A stop that came while the start still cleared leftovers is kept:
    the start that follows begins nothing."""
    ml_stack.close()
    assert ml_stack.start() is False
    ml_stack._startup()
    assert stand.fetched == [] and ml_stack._thread is None


def test_nothing_starts_while_the_owners_switch_is_off(stand):
    stand.switch = False
    assert ml_stack.start() is False
    assert stand.fetched == [] and not (stand.tmp / "ml").exists()


def test_a_ready_stack_is_not_built_again(stand):
    stand.run()
    assert ml_stack.start() is False


def test_the_next_start_clears_what_no_pointer_names_and_keeps_what_is_on_the_path(stand, monkeypatch):
    stand.run()
    root = stand.tmp / "ml"
    old, loaded = root / "aaaaaaaaaaaa", root / "bbbbbbbbbbbb"
    old.mkdir()
    loaded.mkdir()
    (root / "tmp").mkdir()
    (root / "core-wheels").mkdir()                  # stage 1's, left where a scanner held a wheel
    monkeypatch.setattr(sys, "path", [*sys.path, str(loaded)])
    ml_stack._clean_up()
    assert not old.exists() and not (root / "tmp").exists() and not (root / "wheels").exists()
    assert not (root / "core-wheels").exists()
    assert loaded.exists() and stand.folder("v-cuda").exists()


def test_a_stop_ends_the_wait_and_the_next_start_goes_on(stand):
    stand.music.set(True)
    assert ml_stack.start()
    assert _until(lambda: ml_stack.state()["phase"] == "waiting")
    ml_stack.stop()
    ml_stack.join()
    assert ml_stack.state()["phase"] == "idle"
    stand.music.set(False)
    assert ml_stack.start()
    ml_stack.join()
    assert ml_stack.state()["phase"] == "done" and len(stand.fetched) == 2


def test_attach_refuses_a_process_that_holds_another_stack_and_takes_its_own_import_again(
        tmp_path, monkeypatch):
    """Torch held from elsewhere (a copy a launcher from before the split
    left) is another stack: refused. Torch an earlier attach of this folder
    imported — its CUDA context refused, the switch turned off meanwhile —
    is this one: taken again, never a refusal no restart can end."""
    folder = tmp_path / "ml" / "abc"
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(__file__=str(tmp_path / "site" / "torch" / "__init__.py")))
    with pytest.raises(RuntimeError, match="already in this process"):
        ml_stack.attach(folder)
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(__file__=str(folder / "torch" / "__init__.py")))
    assert ml_stack._held_elsewhere(folder) == []
    assert ml_stack._held_elsewhere(None) == []        # the stack on the path the process started with


def test_a_switch_turned_off_before_the_attach_imports_nothing(tmp_path, monkeypatch):
    imported = []
    monkeypatch.setattr(ml_stack, "_import_torch", lambda: imported.append(True))
    # whatever this test process imported before, and whatever its path holds
    monkeypatch.setattr(ml_stack, "_held_elsewhere", lambda folder: [])
    monkeypatch.setattr(ml_stack, "foreign", lambda folder=None: {})
    ml_stack._stop.set()
    try:
        with pytest.raises(ml_stack.Stopped):
            ml_stack.attach(tmp_path / "ml" / "abc")
    finally:
        ml_stack._stop.clear()
    assert imported == [] and str(tmp_path / "ml" / "abc") not in sys.path


_FAKE_TORCH = """
import os
__version__ = "2.12.0+cu126"
class _Cuda:
    class OutOfMemoryError(RuntimeError):
        pass
    @staticmethod
    def is_available():
        return True
cuda = _Cuda
def ones(n, device=None):
    raise RuntimeError(os.environ["FAKE_CUDA_ERROR"])
"""


@pytest.mark.parametrize("error, said", [
    ("CUDA error: out of memory\nCUDA kernel errors might be asynchronously reported", "busy"),
    ("CUDA error: CUDA-capable device(s) is/are busy or unavailable\nFor debugging", "busy"),
    ("CUDA error: no kernel image is available for execution on the device\nCompile with", "refused"),
])
def test_the_check_refuses_the_cuda_build_only_for_a_gpu_it_cannot_run_on(tmp_path, monkeypatch, error, said):
    """A GPU out of memory or held by another program (HQPlayer's filters)
    is a moment's state: the check fails, with Try again. A GPU the build
    has no code for refuses it, and the processor's build is laid in (D7).
    Either way one line of the error is said."""
    import json
    import os
    import subprocess
    (tmp_path / "torch").mkdir()
    (tmp_path / "torch" / "__init__.py").write_text(_FAKE_TORCH)
    for name in ("torchaudio", "torchvision", "transformers", "sentence_transformers", "librosa",
                 "ctranslate2"):
        (tmp_path / f"{name}.py").write_text("")
    out = subprocess.run([sys.executable, "-I", "-c", ml_stack._CHECK, str(tmp_path), "cuda"],
                         capture_output=True, text=True, env=dict(os.environ, FAKE_CUDA_ERROR=error))
    answer = json.loads(out.stdout.strip().splitlines()[-1])
    first = "RuntimeError: " + error.split("\n")[0]
    if said == "busy":
        assert answer["busy"] == first and answer["cuda"] is True
        monkeypatch.setattr(ml_stack, "_run_tool", lambda args, timeout: subprocess.CompletedProcess(
            args, 0, out.stdout, ""))
        with pytest.raises(ml_stack.Failed) as failed:
            ml_stack._check(tmp_path, "win-amd64-cu126")
        assert failed.value.failure == {"kind": "check", "detail": first} and failed.value.busy
    else:
        assert answer["cuda"] is False and answer["cuda_error"] == first and "busy" not in answer


def test_an_update_whose_lock_moved_the_stack_lays_in_the_new_one_and_attaches_it_live(stand):
    """A stack runs only on the core it was resolved with (P5): stage 1
    started the node without the last release's folder, and this stage lays
    in this release's and attaches it, with no restart; the old folder goes
    at the next start."""
    old = stand.tmp / "ml" / "0ld5tack0000"
    old.mkdir(parents=True)
    python_env.write_ml_state({"ready": old.name})
    state = stand.run()
    new = stand.folder("v-cuda")
    assert (state["phase"], state["attached"]) == ("done", True) and stand.attached == [new]
    assert (stand.site / python_env.ML_PTH).read_text(encoding="utf-8").strip() == str(new)
    assert python_env.ml_state()["ready"] == new.name
    ml_stack._clean_up()
    assert not old.exists() and new.exists()


def test_the_disk_is_asked_only_for_the_pre_warm_models_the_cache_lacks(stand):
    """An update's new stack, a reinstall: the models downloaded before stay
    in the Hugging Face cache, and are not priced again."""
    import model_cache
    repo, name = ml_stack._PREWARM_FILES["clap"]
    snapshot = stand.hub / f"models--{repo.replace('/', '--')}" / "snapshots" / model_cache.HUB_REVISIONS[repo]
    snapshot.mkdir(parents=True)
    (snapshot / name).write_bytes(b"w")
    stand.free = 1_000
    state = stand.run()
    entries = stand.lock["v-cuda"]
    assert state["failure"]["need"] == (sum(e.size + e.unpacked for e in entries)
                                        + locks.MODEL_BYTES["text"] + ml_stack.MARGIN_BYTES)


def test_each_pre_warm_model_is_priced_by_a_pinned_file_its_loader_reads():
    import model_cache
    import translation
    assert set(ml_stack._PREWARM_FILES) == set(locks.MODEL_BYTES)
    for repo, name in ml_stack._PREWARM_FILES.values():
        assert repo in model_cache.HUB_REVISIONS
        assert name in (translation.CT2_FILES if repo == translation.CT2_REPO else model_cache.HUB_FILES[repo])


def test_a_torch_that_does_not_load_after_the_attach_is_said_and_tried_again(stand, monkeypatch):
    """The import passed and the profile cannot use it (a CUDA context the
    GPU's memory refused): the reason is said, never a silent switch-off,
    and Try again takes it."""
    import hardware_profile
    real_attach = stand.attach
    refusals = ["RuntimeError: CUDA error: out of memory"]

    def attach(folder):
        if refusals:
            monkeypatch.setattr(hardware_profile, "not_loaded", refusals.pop())
            stand.attached.append(folder)
            return SimpleNamespace(ml_available=False, models="absent", prewarm_keys=())
        return real_attach(folder)

    monkeypatch.setattr(ml_stack, "attach", attach)
    state = stand.run()
    assert state["phase"] == "failed"
    assert state["failure"] == {"kind": "check", "detail": "RuntimeError: CUDA error: out of memory"}
    assert ml_stack.try_again()
    ml_stack.join()
    assert ml_stack.state()["phase"] == "done" and len(stand.attached) == 2


def test_a_start_whose_driver_does_not_answer_is_said_with_try_again(stand, monkeypatch):
    import subprocess
    answers = [subprocess.TimeoutExpired(["nvidia-smi"], 30)]

    def driver():
        if answers:
            raise answers.pop()
        return stand.driver

    monkeypatch.setattr(ml_stack, "_nvidia_driver", driver)
    ml_stack._machine_cache.clear()                # a start: nothing asked yet
    ml_stack._startup()
    state = ml_stack.state()
    assert state["phase"] == "failed" and state["failure"]["kind"] == "error"
    assert state["failure"]["detail"].startswith("TimeoutExpired: ")
    assert state["download_bytes"] is None         # not asked again to say so
    assert ml_stack.try_again()
    ml_stack.join()
    assert ml_stack.state()["phase"] == "done"


def test_the_switch_turned_off_ends_a_pre_warm_still_waiting(stand, monkeypatch):
    real_attach = stand.attach

    def attach(folder):
        stand.music.set(True)
        return real_attach(folder)

    monkeypatch.setattr(ml_stack, "attach", attach)
    assert ml_stack.start()
    assert _until(lambda: stand.attached and ml_stack._prewarm_thread is not None)
    ml_stack.stop()                                # the switch off
    ml_stack.join()
    assert stand.prewarmed == [] and ml_stack.state()["phase"] == "done"


def test_a_word_is_said_at_a_phase_change_and_progress_at_most_twice_a_second(monkeypatch):
    told = []
    monkeypatch.setattr(ml_stack, "_tell", lambda: told.append(time.monotonic()))
    monkeypatch.setattr(ml_stack, "_state", {"phase": "idle"})
    monkeypatch.setattr(ml_stack, "_said_at", 0.0)
    ml_stack._set(phase="downloading", done=0, total=10)
    for i in range(50):
        ml_stack._set(say=False, done=i)
    assert len(told) == 1
    ml_stack._set(phase="unpacking", step=1, steps=2)
    assert len(told) == 2 and "done" not in ml_stack._state
    threading.Event().wait(0.6)
    ml_stack._set(say=False, step=2)
    assert len(told) == 3


def test_the_models_are_coming_from_the_first_moment_to_the_attach(stand, monkeypatch):
    """B-556: what a node will have is one judgement — true before the
    stage's first word, through every phase of it, false once it attached."""
    said = []
    monkeypatch.setattr(ml_stack, "_tell", lambda: said.append((ml_stack._state["phase"], ml_stack.coming())))
    assert ml_stack.coming()
    assert stand.run()["phase"] == "done"
    assert {phase for phase, _ in said} == {"downloading", "unpacking", "checking", "done"}
    assert all(coming is (phase != "done") for phase, coming in said)
    assert not ml_stack.coming()


def test_a_stage_that_failed_brings_no_models_until_it_is_tried_again(stand):
    stand.free = 1_000
    assert stand.run()["phase"] == "failed" and not ml_stack.coming()
    stand.free = 10 ** 12
    assert ml_stack.try_again()
    ml_stack.join()
    assert ml_stack.state()["phase"] == "done" and stand.models == "on"


def test_no_models_come_with_the_switch_off_to_a_machine_with_no_stack_or_to_an_image(stand, monkeypatch):
    stand.switch = False
    assert not ml_stack.coming()
    stand.switch = True
    assert ml_stack.coming()
    with monkeypatch.context() as m:
        m.setattr(locks, "ml_variant", lambda cuda: None)             # an Intel Mac
        assert not ml_stack.coming()
    # a stack ready and taken at the next start is still what the node will have
    monkeypatch.setattr(ml_stack, "_state", {"phase": "done", "attached": False})
    assert ml_stack.coming()
    import hardware_profile
    monkeypatch.setattr(ml_stack, "applies", lambda: False)           # an image asks nothing
    monkeypatch.setattr(hardware_profile, "models_switch", lambda: pytest.fail("asked of an image"))
    assert not ml_stack.coming()


def test_what_the_stage_still_writes_shrinks_to_nothing_as_it_goes(stand, monkeypatch):
    """dump_common counts it as taken: every wheel and what it unpacks to at
    the first moment, a half-downloaded wheel by what it lacks, a laid one no
    more, the pre-warm models while this process has no stack — and nothing
    once the stage ended, failed, or is not owed."""
    monkeypatch.setattr(ml_stack, "_prewarm_bytes", lambda: 1_000_000)
    alpha, beta = stand.lock["v-cuda"]
    whole = sum(e.size + e.unpacked for e in (alpha, beta)) + 1_000_000
    assert ml_stack.to_write() == whole
    wheels = stand.tmp / "ml" / "wheels"
    wheels.mkdir(parents=True)
    (wheels / alpha.filename).write_bytes(b"a" * alpha.size)
    (wheels / f"{beta.filename}.part").write_bytes(b"b" * 100)
    assert ml_stack.to_write() == whole - alpha.size - 100
    # the fetch renames the `.part` to the wheel between the two reads: still held once
    size = ml_stack._size

    def renamed(path):
        held = size(path)
        if path.name == f"{beta.filename}.part" and held:
            (wheels / beta.filename).write_bytes(b"b" * beta.size)
            path.unlink()
        return held
    with monkeypatch.context() as m:
        m.setattr(ml_stack, "_size", renamed)
        assert ml_stack.to_write() == whole - alpha.size - 100
    assert ml_stack.to_write() == whole - alpha.size - beta.size
    (wheels / beta.filename).rename(wheels / f"{beta.filename}.part")
    (wheels / f"{beta.filename}.part").write_bytes(b"b" * 100)
    ml_stack._write_state({"building": locks.stack_name([alpha, beta]), "laid": [alpha.filename]})
    assert ml_stack.to_write() == beta.size - 100 + beta.unpacked + 1_000_000
    ml_stack._write_state({"ready": locks.stack_name([alpha, beta])})
    stand.folder("v-cuda").mkdir(parents=True)
    assert ml_stack.to_write() == 1_000_000                 # built, not attached yet: its models alone
    for state in ({"phase": "failed"}, {"phase": "done", "attached": False}):
        monkeypatch.setattr(ml_stack, "_state", state)
        assert ml_stack.to_write() == 0
    # attached, its pre-warm still waits for a pause or fetches: the models yet to come
    fetching = threading.Event()
    monkeypatch.setattr(ml_stack, "_prewarm_thread", threading.Thread(target=fetching.wait, daemon=True))
    ml_stack._prewarm_thread.start()
    monkeypatch.setattr(ml_stack, "_state", {"phase": "done", "attached": True})
    stand.models = "on"
    assert ml_stack.to_write() == 1_000_000
    fetching.set()
    ml_stack._prewarm_thread.join()
    assert ml_stack.to_write() == 0
    monkeypatch.setattr(ml_stack, "_state", {"phase": "idle"})
    assert ml_stack.to_write() == 0
    stand.models, stand.switch = "absent", False
    assert ml_stack.to_write() == 0


def test_a_dump_beside_the_stage_finds_only_the_disk_the_stage_leaves(stand, monkeypatch, tmp_path):
    """The owner's case at today's size: 47 GB free, 42 asked, 13.2 still to be
    written by a CUDA node's stage. Each priced the disk alone, so both
    began. The refusal says for whom room is kept; once the stage ended the same disk
    is the dump's own."""
    import dump_job
    mb = pytest.importorskip("mb_dump_load")
    monkeypatch.setattr(mb, "_DATA", str(tmp_path / "mbdump"))
    monkeypatch.setattr(mb, "stats", lambda: {"loaded": False, "size_bytes": 0, "begun_bytes": 0})
    monkeypatch.setattr(mb, "working_bytes", lambda: 0)
    monkeypatch.setattr(mb, "_spool_names", lambda: ())
    monkeypatch.setattr(mb, "to_mend", lambda: False)
    monkeypatch.setattr("dump_common.free_in_database", lambda: stand.free)
    monkeypatch.setattr(ml_stack, "to_write", lambda: 13_200_000_000)
    stand.free = 47_000_000_000
    budget = mb.disk_budget()
    assert (budget["free_gb"], budget["kept_gb"], budget["can_fit"]) == (33.8, 13.2, False)
    job = dump_job.DumpJob("test", "mb_dump_load", "test", read=lambda k: None, write=lambda k, v: None,
                           notify=lambda: None)
    with pytest.raises(dump_job.InsufficientDisk) as refused:
        job.start()
    assert str(refused.value) == ("Not enough room on the disk: this needs about 42 GB, and 33.8 GB are free "
                                  "once the AI models have their room.")
    monkeypatch.setattr(ml_stack, "to_write", lambda: 0)
    budget = mb.disk_budget()
    assert (budget["free_gb"], budget["kept_gb"], budget["can_fit"]) == (47.0, 0.0, True)
    stand.free = 5_000_000_000
    with pytest.raises(dump_job.InsufficientDisk) as refused:
        job.start()
    assert str(refused.value) == "Not enough room on the disk: this needs about 42 GB, and 5.0 GB are free."


def test_the_other_answers_are_asked_again_where_the_stage_begins_ends_or_fails(monkeypatch):
    """The Library's wake beside the stage's word: what the other answers say
    of the models to come moved — never at its bytes or its steps."""
    settings_router = pytest.importorskip("routers.settings")
    told, woken = [], []
    monkeypatch.setattr(settings_router, "_models_stage_said", None)
    monkeypatch.setattr(settings_router, "_tell_library_streams", told.append)
    monkeypatch.setattr(settings_router, "notify_library_subscribers", lambda: woken.append(len(told)))
    for phase in ("downloading", "downloading", "waiting", "unpacking", "unpacking", "checking", "failed",
                  "failed", "downloading", "done", "idle"):
        settings_router.tell_models_stage({"phase": phase})
    assert told == ["models_stage"] * 11
    assert woken == [1, 7, 9, 10]
    # a start that fails before its first word is news too
    monkeypatch.setattr(settings_router, "_models_stage_said", None)
    settings_router.tell_models_stage({"phase": "failed"})
    assert len(woken) == 5


def _dist(folder: Path, name: str, version: str) -> None:
    info = folder / f"{name}-{version}.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n")


def test_what_an_old_copy_left_shadowing_the_stack_is_foreign_and_never_run(tmp_path, monkeypatch):
    """A stack runs only on the core it was resolved with (P5): the
    packages a process would import make one of this release's stacks
    whole, or none is run — what an unfinished uninstall left in
    site-packages comes first on the path and is foreign; at the folder's
    own versions, it is that stack."""
    monkeypatch.setattr(locks, "stack_partitions", lambda: {"abc": {"torch": "2.12.0", "numba": "0.68.1"}})
    site, folder = tmp_path / "site", tmp_path / "ml" / "abc"
    _dist(folder, "torch", "2.12.0")
    _dist(folder, "numba", "0.68.1")
    site.mkdir()
    monkeypatch.setattr(sys, "path", [str(site)])
    assert ml_stack.foreign() == {}                              # no stack on the path
    assert ml_stack.foreign(folder) == {}                        # the folder's, whole
    _dist(site, "torch", "2.11.0")
    assert ml_stack.foreign(folder) == {"torch": "2.11.0", "numba": "0.68.1"}
    assert ml_stack.foreign() == {"torch": "2.11.0"}             # short of a package: no stack either
    monkeypatch.setattr(ml_stack, "_held_elsewhere", lambda folder: [])   # this test process holds torch
    with pytest.raises(RuntimeError, match=r"old copy .* \(numba 0.68.1, torch 2.11.0\)"):
        ml_stack.attach(folder)
    assert str(folder) not in sys.path
    import shutil
    shutil.rmtree(site / "torch-2.11.0.dist-info")
    _dist(site, "torch", "2.12.0")                               # left at the folder's own version
    assert ml_stack.foreign(folder) == {}


def test_a_start_beside_an_old_copys_leftovers_runs_without_the_models_and_says_why(monkeypatch):
    import hardware_profile
    monkeypatch.setattr(hardware_profile, "models_switch", lambda: True)
    monkeypatch.setattr(hardware_profile.importlib.util, "find_spec", lambda name: object())
    monkeypatch.setattr(ml_stack, "applies", lambda: True)
    monkeypatch.setattr(ml_stack, "foreign", lambda folder=None: {"torch": "2.9.1+cu126"})
    monkeypatch.setattr(hardware_profile, "not_loaded", None)
    assert hardware_profile._detect_hardware()[-1] == "absent"
    assert hardware_profile.not_loaded == "an old copy of the AI models is still installed (torch 2.9.1+cu126)"


def test_a_stack_an_old_copy_shadows_is_ready_at_the_next_start_and_taken_there(stand, monkeypatch):
    """The stack is built and not attached this session — what pip left of
    the old copy would shadow it —; the next start, the rest removed,
    attaches it with nothing built again."""
    real_attach = stand.attach
    leftovers = [True]

    def attach(folder):
        if leftovers:
            raise RuntimeError("an old copy of the AI models is still in site-packages (torch 2.11.0)")
        return real_attach(folder)

    monkeypatch.setattr(ml_stack, "attach", attach)
    state = stand.run()
    assert (state["phase"], state["attached"]) == ("done", False) and stand.attached == []
    assert python_env.ml_state()["ready"] == stand.folder("v-cuda").name
    leftovers.clear()                                            # the next start: stage 1 removed them
    monkeypatch.setattr(ml_stack, "_state", {"phase": "idle"})
    state = stand.run()
    assert (state["phase"], state["attached"]) == ("done", True)
    assert stand.attached == [stand.folder("v-cuda")] and len(stand.fetched) == 1


def test_a_start_that_fails_with_the_switch_off_says_nothing_and_a_turn_on_asks_again(stand, monkeypatch):
    """With nothing asked of it, a failure at the start has no row: the
    switch stays where the owner turns it; his turn-on asks the machine
    again, and says what stops it with Try again."""
    import subprocess
    answers = [subprocess.TimeoutExpired(["nvidia-smi"], 30)] * 2

    def driver():
        if answers:
            raise answers.pop()
        return stand.driver

    monkeypatch.setattr(ml_stack, "_nvidia_driver", driver)
    monkeypatch.setattr(ml_stack, "_variant", lambda: (ml_stack._driver(), stand.variant)[1])
    ml_stack._machine_cache.clear()
    stand.switch = False
    ml_stack._startup()
    assert ml_stack.state()["phase"] == "idle"
    stand.switch = True
    ml_stack.switch_on()
    state = ml_stack.state()
    assert state["phase"] == "failed" and state["failure"]["detail"].startswith("TimeoutExpired: ")
    assert ml_stack.try_again()
    ml_stack.join()
    assert ml_stack.state()["phase"] == "done"


def test_the_switch_turned_off_clears_a_failure_and_try_again_with_nothing_owed_says_none(stand):
    stand.free = 1_000
    assert stand.run()["phase"] == "failed"
    stand.switch = False
    ml_stack.switch_off()
    assert ml_stack.state()["phase"] == "idle"
    assert ml_stack.try_again() is False and ml_stack.state()["phase"] == "idle"
    stand.switch = True
    assert stand.run()["phase"] == "failed"
    stand.models = "on"                             # the stack runs, its folder ready: nothing is owed
    stand.folder("v-cuda").mkdir(parents=True)
    ml_stack._write_state({"ready": stand.folder("v-cuda").name})
    assert ml_stack.try_again() is False
    assert ml_stack.state()["phase"] == "idle"


def test_try_again_leaves_the_machines_facts_of_a_stage_that_runs_alone(stand):
    ml_stack._machine_cache["bytes"] = 7
    assert ml_stack.try_again() is False            # the stage is not failed
    assert ml_stack._machine_cache == {"bytes": 7, "driver": stand.driver, "tier": "standard"}


def test_a_folder_built_again_beside_the_old_copy_that_runs_is_recorded_whole(stand):
    """The ready folder gone while a whole old copy runs: built again, its
    record is a ready one — no build left marked unfinished (its wheels
    would never go) — and it runs from the next start."""
    stand.models = "on"
    stand.runs_from = stand.site
    folder = stand.folder("v-cuda")
    python_env.write_ml_state({"ready": folder.name})
    state = stand.run()
    assert (state["phase"], state["attached"]) == ("done", False)
    st = python_env.ml_state()
    assert st["ready"] == folder.name and "building" not in st and "laid" not in st
    assert (stand.site / python_env.ML_PTH).read_text(encoding="utf-8").strip() == str(folder)
    ml_stack._clean_up()
    assert not (stand.tmp / "ml" / "wheels").exists()


def test_an_attach_an_old_copy_refuses_waits_for_no_pause_in_the_music(stand, monkeypatch):
    def attach(folder):
        refused = ml_stack._refusal(folder)
        if refused is not None:
            raise RuntimeError(refused)
        return stand.attach(folder)

    monkeypatch.setattr(ml_stack, "attach", attach)
    monkeypatch.setattr(ml_stack, "foreign", lambda folder=None: {"torch": "2.11.0"})
    folder = stand.folder("v-cuda")
    folder.mkdir(parents=True)
    python_env.write_ml_state({"ready": folder.name})
    stand.music.set(True)
    assert ml_stack.start()
    assert _until(lambda: ml_stack.state()["phase"] == "done")
    assert ml_stack.state()["attached"] is False and stand.attached == []
    assert "waiting" not in [t.get("phase") for t in stand.told]
    stand.music.set(False)


def test_the_pre_warms_price_reads_the_hub_cache_where_huggingface_hub_does(stand, monkeypatch, tmp_path):
    """HF_HUB_CACHE, else the older HUGGINGFACE_HUB_CACHE, else HF_HOME's
    hub — "~" expanded as the hub expands it —; and the translator a node
    converted, which its loader takes first, is not downloaded again."""
    import model_cache
    ml_stack._machine_cache["tier"] = "full"
    every = sum(locks.MODEL_BYTES[m] for m in locks.PREWARM_MODELS["full"])
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("HF_HUB_CACHE")
    monkeypatch.delenv("HF_HOME", raising=False)
    monkeypatch.setenv("HUGGINGFACE_HUB_CACHE", "~/older-hub")
    repo, name = ml_stack._PREWARM_FILES["clap"]
    snapshot = (tmp_path / "home" / "older-hub" / f"models--{repo.replace('/', '--')}" / "snapshots"
                / model_cache.HUB_REVISIONS[repo])
    snapshot.mkdir(parents=True)
    (snapshot / name).write_bytes(b"w")
    assert ml_stack._prewarm_bytes() == every - locks.MODEL_BYTES["clap"]
    converted = model_cache.ct2_model_dir()
    converted.mkdir(parents=True)
    (converted / "model.bin").write_bytes(b"m")
    assert ml_stack._prewarm_bytes() == every - locks.MODEL_BYTES["clap"] - locks.MODEL_BYTES["translate"]


# -- a power cut (POWER-CUT-1) ------------------------------------------------------------

def _next_start(stand) -> None:
    """A process that holds no stack yet, and reads state.json anew."""
    stand.models, stand.runs_from, ml_stack._ml_said = "absent", None, None


def test_a_wheel_is_on_the_disk_before_the_state_says_it_is_laid(stand, monkeypatch):
    """state.json is on the disk as it is renamed, the wheel's files were not:
    `laid` stood for a package full of zeros (until 2026-12-29)."""
    big = wheel(stand.source, "beta", "2.0", {"beta/__init__.py": "B = 2\n" + "# more\n" * 500})
    stand.lock["v-cuda"][1] = _entry(big, "beta", "2.0", ("beta",))
    disk = Disk(monkeypatch)
    said = []
    write = python_env.write_ml_state

    def write_state(state):
        said.append((list(state.get("laid", [])), [p.name for p in disk.unwritten(stand.folder("v-cuda"))]))
        write(state)
    monkeypatch.setattr(python_env, "write_ml_state", write_state)
    monkeypatch.setattr(ml_stack, "_write_state", write_state)
    assert stand.run()["phase"] == "done"
    assert any(big.name in laid for laid, _ in said)
    assert all(not unwritten for _, unwritten in said)


@pytest.mark.parametrize("ready", [False, True], ids=["laid", "ready"])
def test_a_laid_wheel_that_came_back_as_zeros_is_laid_again_after_the_failed_check(stand, monkeypatch, ready):
    """A node of 0.3.25 or before: each Try again checked the same damaged
    folder and failed as before, and only deleting the folder helped."""
    folder = stand.folder("v-cuda")
    assert stand.run()["phase"] == "done"
    data = folder / "beta" / "data.txt"
    zeros(data)
    alpha, beta = (e.filename for e in stand.lock["v-cuda"])
    if not ready:
        python_env.write_ml_state({"building": folder.name, "variant": "v-cuda", "laid": [alpha, beta]})
    _next_start(stand)
    broken = ml_stack.Failed({"kind": "check", "detail": "ImportError: source code string cannot contain null bytes"})

    def check(at, variant):
        if b"\0" in data.read_bytes():
            raise broken
        return {"torch": "2.12.0", "cuda": True}
    monkeypatch.setattr(ml_stack, "_check", check)
    take = ml_stack._take

    def attach(at):
        check(at, "v-cuda")
        take(at)
    monkeypatch.setattr(ml_stack, "_take", attach)
    stand.fetched.clear()
    state = stand.run()
    assert state["phase"] == "done", state
    assert data.read_text() == "x" * 50 and python_env.ml_state()["ready"] == folder.name
    assert [names for names, _ in stand.fetched if names] in ([], [[beta]])     # alpha is neither fetched nor laid


def test_a_ready_stack_whose_package_lost_its_name_is_laid_again(stand):
    """METADATA of zeros names no package: the stack read as an old copy's
    leftovers, "On from the next start", at every start."""
    folder = stand.folder("v-cuda")
    assert stand.run()["phase"] == "done" and ml_stack.foreign(folder) == {}
    zeros(folder / "beta-2.0.dist-info" / "METADATA")
    assert ml_stack.foreign(folder) == {"alpha": "1.0"}
    _next_start(stand)
    stand.attached.clear()
    assert stand.run()["phase"] == "done" and stand.attached == [folder]
    assert ml_stack.foreign(folder) == {}


def test_a_check_that_fails_on_whole_wheels_fails_once(stand, monkeypatch):
    stand.answers["v-cuda"] = ml_stack.Failed({"kind": "check", "detail": "ImportError: DLL load failed"})
    checked = []
    monkeypatch.setattr(ml_stack, "_check", lambda folder, variant: (
        checked.append(folder), stand.check(folder, variant))[1])
    assert stand.run()["phase"] == "failed" and len(checked) == 1


def test_the_wheels_are_looked_at_in_a_pause_of_the_music(stand, monkeypatch):
    """The CUDA stack is 4.6 GB to read."""
    look, looked = python_env.holed, []
    monkeypatch.setattr(python_env, "holed", lambda *a: looked.append(stand.music.active) or look(*a))

    def check(folder, variant):
        stand.music.set(True)                           # it starts while the check runs
        raise ml_stack.Failed({"kind": "check", "detail": "ImportError: DLL load failed"})
    monkeypatch.setattr(ml_stack, "_check", check)
    assert ml_stack.start()
    assert _until(lambda: ml_stack.state()["phase"] in ("waiting", "failed"))
    assert ml_stack.state()["phase"] == "waiting" and looked == []
    stand.music.set(False)
    ml_stack.join()
    assert looked == [False] and ml_stack.state()["phase"] == "failed"


@pytest.mark.parametrize("where", ["the check", "the attach"])
def test_a_gpu_another_program_holds_says_nothing_of_the_wheels(stand, monkeypatch, where):
    looked = []
    monkeypatch.setattr(python_env, "holed", lambda *a: looked.append(1) or [])
    said = "CUDA error: out of memory"
    if where == "the check":
        stand.answers["v-cuda"] = ml_stack.Failed({"kind": "check", "detail": said}, busy=True)
    else:
        def held():
            raise RuntimeError(said)
        monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(
            cuda=SimpleNamespace(is_available=lambda: True, mem_get_info=held)))
        monkeypatch.setattr(ml_stack, "attach", lambda folder: ml_stack._import_torch())
    state = stand.run()
    assert state["phase"] == "failed" and said in state["failure"]["detail"] and looked == []


def test_a_state_a_power_cut_damaged_is_said_and_the_stack_laid_again(stand, caplog):
    assert stand.run()["phase"] == "done"
    zeros(stand.tmp / "ml" / "state.json")
    assert python_env.ml_state() == {} and "damaged" in caplog.text
    _next_start(stand)
    assert stand.run()["phase"] == "done"
    assert python_env.ml_state()["ready"] == stand.folder("v-cuda").name


# -- the internet answers (F6) -------------------------------------------------------------

@pytest.fixture
def offline(stand, monkeypatch):
    """The stand with its downloads failing as `cut` says; None: they come."""
    fetch = downloads.fetch_wheels
    stand.cut = urllib.error.URLError(OSError(8, "nodename nor servname provided"))
    stand.tries = 0

    def fetch_wheels(*a, **k):
        stand.tries += 1
        if stand.cut is not None:
            raise stand.cut
        return fetch(*a, **k)
    monkeypatch.setattr(downloads, "fetch_wheels", fetch_wheels)
    return stand


def test_a_download_that_met_no_network_goes_on_at_the_internets_word(offline):
    """The light comes back before the router does: the node starts, its
    download fails, and the model stack waited for the person's Try again
    while the database went on by itself (until 2026-12-29)."""
    import seed_import
    assert offline.run()["phase"] == "failed" and offline.tries == 1
    offline.cut = None
    seed_import.internet_answers()
    assert _until(lambda: ml_stack.state()["phase"] == "done"), ml_stack.state()
    assert offline.tries == 2 and offline.attached == [offline.folder("v-cuda")]


def test_two_words_before_a_try_begins_make_one_try(offline, monkeypatch):
    offline.run()
    said, again = threading.Event(), ml_stack.try_again
    monkeypatch.setattr(ml_stack, "try_again", lambda: said.wait(WAIT) and again())
    ml_stack.network_answers()
    ml_stack.network_answers()
    [going] = [t for t in threading.enumerate() if t.name == "ml-stack-again"]
    said.set()
    going.join(WAIT)
    ml_stack.join()
    assert offline.tries == 2 and ml_stack.state()["phase"] == "failed"


def test_a_word_that_comes_while_a_try_is_out_is_not_lost(offline, monkeypatch):
    fetch = downloads.fetch_wheels

    def answers_meanwhile(*a, **k):
        try:
            return fetch(*a, **k)
        finally:
            if offline.tries == 1:
                offline.cut = None
                ml_stack.network_answers()
    monkeypatch.setattr(downloads, "fetch_wheels", answers_meanwhile)
    assert ml_stack.start()
    assert _until(lambda: ml_stack.state()["phase"] == "done"), ml_stack.state()
    assert offline.tries == 2


@pytest.mark.parametrize("why", ["refused", "server", "disk", "check", "switch"])
def test_no_other_failure_is_tried_again_by_the_internets_word(offline, why):
    if why == "refused":
        offline.cut = downloads.Refused("not the file this release's lock names")
    elif why == "server":
        offline.cut = urllib.error.HTTPError("https://wheels.example/a", 404, "Not Found", None, None)
    elif why == "disk":
        offline.cut = OSError(errno.ENOSPC, "No space left on device")
    elif why == "check":
        offline.cut = None
        offline.answers["v-cuda"] = ml_stack.Failed({"kind": "check", "detail": "ImportError"})
    assert offline.run()["phase"] == "failed"
    if why == "switch":
        offline.switch = False
        ml_stack.switch_off()
    tries = offline.tries
    before = ml_stack._thread
    ml_stack.network_answers()
    assert not [t for t in threading.enumerate() if t.name == "ml-stack-again"]
    assert offline.tries == tries and ml_stack._thread is before


def test_the_internets_word_tries_no_failure_that_came_after_the_networks(offline):
    """The download met no network, and Try again a full disk: what failed
    last is the disk."""
    assert offline.run()["failure"]["kind"] == "download"
    offline.cut, offline.free = None, 1_000
    assert ml_stack.try_again()
    ml_stack.join()
    assert ml_stack.state()["failure"]["kind"] == "disk"
    ml_stack.network_answers()
    assert not [t for t in threading.enumerate() if t.name == "ml-stack-again"]
    assert ml_stack.state()["phase"] == "failed"
