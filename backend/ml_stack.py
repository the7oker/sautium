"""The model stack on a launcher: installed in the background, attached to the
running node without a restart (FIRST-RUN-1, stage 2).

The launcher lays in the core before the backend's first start (stage 1,
desktop/service_manager.py), so the node opens as a Nano node after ~0.7 GB.
This process then installs the model stack of its platform's lock
(desktop/locks.py) into a folder of its own beside the runtime,
<project root>/ml/<the stack's hash>/, in one worker thread:

1. the disk priced first — the wheels, what they unpack to, the profile's
   pre-warm set where this process has no stack yet, and 2 GB besides:
   short, nothing starts, and the state says the numbers (D6);
2. the wheels downloaded, four at a time, each checked against the lock
   (desktop/downloads.fetch_wheels) — while HQPlayer plays too: it costs the
   music nothing;
3. each wheel unpacked by pip with no index (--target, put on the disk,
   then merged file by file into the folder), at a pause in the music
   (load_meter.listening, the music's hold alone: the quiet hours do not
   hold it, D8);
4. a ready check in a process of its own, at a pause too: the stack
   imports and one operation runs on the device. A CUDA build whose GPU
   torch cannot use (a driver older than the build needs, a GPU it has no
   code for) is replaced by the processor's, and that is said (D7); a GPU
   out of memory or held by another program fails the check, with Try again;
5. the pointer written (desktop/python_env.write_ml_pointer): from here
   every process of the runtime has the stack at its start;
6. the attach: this process, Nano because the stack was absent or the
   owner's switch off, takes the stack now, at a pause in the music.

A stack runs only on the core it was resolved with (FIRST-RUN-1 P5): an
update whose lock moved the stack starts without the old folder (stage 1
removes its pointer), and this stage lays in the new one and attaches it
the same way. What the steps leave is cleared at the next start, when no
process holds it: the wheels, the folders no pointer names.

A Docker node is out of it: its image carries the stack or does not.
"""

import importlib
import importlib.metadata
import json
import logging
import os
import shutil
import subprocess
import sys
import sysconfig
import threading
import time
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# The stack as a ready check imports it, and as a process that holds any of
# it cannot take it again
STACK = ("torch", "torchaudio", "torchvision", "transformers", "sentence_transformers",
         "librosa", "ctranslate2")
MARGIN_BYTES = 2_000_000_000
_SAY_EVERY_S = 0.5
_CHECK_TIMEOUT_S = 900

_CHECK = """
import json, sys
sys.path.insert(0, sys.argv[1])
want = sys.argv[2]
import torch, torchaudio, torchvision, transformers, sentence_transformers, librosa, ctranslate2
out = {"torch": torch.__version__}
if want == "cuda":
    out["cuda"] = torch.cuda.is_available()
    device = None
    if out["cuda"]:
        try:
            out["op"] = float((torch.ones(1024, device="cuda") * 2).sum().item())
            out["device"] = "cuda"
        except Exception as e:
            said = f"{type(e).__name__}: {(str(e).splitlines() or [''])[0]}"[:300]
            if isinstance(e, torch.cuda.OutOfMemoryError) or "out of memory" in str(e) \
                    or "busy or unavailable" in str(e):
                out["busy"] = said      # the GPU is another program's now (HQPlayer's filters)
            else:                       # a GPU the build has no code for, a context that never comes up
                out["cuda"] = False
                out["cuda_error"] = said
elif want == "mps":
    device = "mps" if torch.backends.mps.is_available() else "cpu"
else:
    device = "cpu"
if device:
    out["device"] = device
    out["op"] = float((torch.ones(1024, device=device) * 2).sum().item())
print(json.dumps(out))
"""


class Stopped(Exception):
    """The node stops: what was done stays, and the next start goes on."""


class Failed(Exception):
    """`busy`: the GPU was another program's at the moment, and nothing is
    said of the packages."""

    def __init__(self, failure: dict, busy: bool = False):
        super().__init__(failure.get("detail") or failure["kind"])
        self.failure, self.busy = failure, busy


_lock = threading.Lock()
_state: dict = {"phase": "idle"}
_said_at = 0.0
_thread: Optional[threading.Thread] = None
_stop = threading.Event()
_closed = False                 # the node is stopping: no stage 2 begins (close)
_cleaning = False               # the start clears leftovers: its own start() follows
_proc: Optional[subprocess.Popen] = None
_unreached = False              # what failed last was a download that met no network
_words = 0                      # of the internet's answers, heard so far (network_answers)


def applies() -> bool:
    """A launcher's backend: Windows or macOS, never an image."""
    import claude_code_runner
    return not claude_code_runner.IN_DOCKER and sys.platform in ("win32", "darwin")


def state() -> dict:
    """What the pages and the launcher's window say of stage 2: the phase
    (idle, downloading, waiting, unpacking, checking, done, failed), its
    bytes or steps, a failure's numbers, whether the CUDA build was refused,
    what turning the models on would download and the tier they make — as
    the start, Try again or a refused build asked them (_machine): None
    until then, and never asked here, where a page's stream or a failure's
    word reads it."""
    with _lock:
        out = dict(_state)
    if applies():
        st = _ml_state()
        out["cuda_refused"] = bool(st.get("cuda_refused"))
        out["cuda_refused_detail"] = st.get("cuda_refused_detail")
        out["download_bytes"] = _machine_cache.get("bytes")
        out["tier"] = "lite" if st.get("cuda_refused") else _machine_cache.get("tier")
    return out


def _set(say: bool = True, **fields) -> None:
    global _said_at
    with _lock:
        if "phase" in fields and fields["phase"] != _state.get("phase"):
            for key in ("done", "total", "step", "steps", "failure"):
                _state.pop(key, None)
        _state.update(fields)
        now = time.monotonic()
        due = say or now - _said_at >= _SAY_EVERY_S
        if due:
            _said_at = now
    if due:
        _tell()


def _tell() -> None:
    from routers.settings import tell_models_stage
    tell_models_stage(state())


# ml/state.json as this process knows it: read once, every write through
# _write_state — no reader opens the file (Windows refuses to replace a file
# another thread holds open)
_ml_said: Optional[dict] = None


def _ml_state() -> dict:
    global _ml_said
    with _lock:
        if _ml_said is None:
            from desktop.python_env import ml_state
            _ml_said = ml_state()
        return dict(_ml_said)


def _write_state(st: dict) -> None:
    global _ml_said
    from desktop.python_env import write_ml_state
    with _lock:
        write_ml_state(st)
        _ml_said = dict(st)


def _nvidia_driver() -> Optional[str]:
    """The NVIDIA driver's version where this Windows machine has one."""
    if sys.platform != "win32" or shutil.which("nvidia-smi") is None:
        return None
    result = subprocess.run(["nvidia-smi", "--query-gpu=driver_version", "--format=csv,noheader"],
                            capture_output=True, text=True, timeout=30,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    line = result.stdout.strip().splitlines()
    return line[0].strip() if result.returncode == 0 and line else None


def _driver() -> Optional[str]:
    if "driver" in _machine_cache:
        return _machine_cache["driver"]
    driver = _machine_cache["driver"] = _nvidia_driver()
    return driver


def _variant() -> Optional[str]:
    """This machine's stack: the CUDA build where an NVIDIA GPU is seen and
    its driver was not refused by a ready check (ml/state.json keeps the
    driver it was refused under: a new driver is tried again)."""
    from desktop import locks
    driver = _driver()
    return locks.ml_variant(cuda=driver is not None and driver != _ml_state().get("cuda_refused"))


def _plan(variant: str) -> tuple:
    """(the stack's entries, its folder's name) for `variant`."""
    from desktop import locks
    entries = locks.entries(locks.load(variant), "ml")
    return entries, locks.stack_name(entries)


# This machine's NVIDIA driver, tier and what turning the models on
# downloads, asked once (nvidia-smi takes a moment): at the start, at Try
# again, after a refused CUDA build
_machine_cache: dict = {}

# What each model of a tier's pre-warm set (locks.MODEL_BYTES) is in the
# Hugging Face hub cache: its repository, and the file that is most of it
_PREWARM_FILES = {"clap": ("laion/clap-htsat-unfused", "pytorch_model.bin"),
                  "text": ("BAAI/bge-m3", "pytorch_model.bin"),
                  "translate": ("Nextcloud-AI/madlad400-3b-mt-ct2-int8", "model.bin")}


def _tier() -> str:
    """The tier this machine will be once its models run (what the profile
    line names while they install): the processor's build is lite, as every
    machine without a GPU is (HARDWARE-TIERS § 4)."""
    if _ml_state().get("cuda_refused"):
        return "lite"
    if "tier" in _machine_cache:
        return _machine_cache["tier"]
    from desktop.utils import detect_hardware_profile
    tier = _machine_cache["tier"] = detect_hardware_profile().name
    return tier


def _prewarm_bytes() -> int:
    """The pre-warm set of the tier this machine will be, less the models
    the hub cache holds at their pinned commit already — an update whose
    stack changed, a reinstall: the models stay where they were downloaded
    —, and the translator where a node converted it (which its loader
    takes first). Read off the cache's own layout, its folder as
    huggingface_hub's constants name it: this process has no
    huggingface_hub until the stack lands."""
    import model_cache
    from desktop import locks

    def expand(path: str) -> str:
        return os.path.expandvars(os.path.expanduser(path))

    home = expand(os.getenv("HF_HOME", os.path.join(
        os.getenv("XDG_CACHE_HOME", os.path.join(os.path.expanduser("~"), ".cache")), "huggingface")))
    hub = Path(expand(os.getenv("HF_HUB_CACHE", os.getenv("HUGGINGFACE_HUB_CACHE", os.path.join(home, "hub")))))
    total = 0
    for model in locks.PREWARM_MODELS[_tier()]:
        repo, name = _PREWARM_FILES[model]
        snapshot = hub / f"models--{repo.replace('/', '--')}" / "snapshots" / model_cache.HUB_REVISIONS[repo]
        held = (snapshot / name).is_file() or (
            model == "translate" and (model_cache.ct2_model_dir() / "model.bin").is_file())
        if not held:
            total += locks.MODEL_BYTES[model]
    return total


def _download_bytes() -> int:
    """What turning the models on downloads here: the stack's wheels and the
    pre-warm set of the tier this machine will be (0: no stack exists for
    this machine)."""
    if "bytes" in _machine_cache:
        return _machine_cache["bytes"]
    variant = _variant()
    size = _machine_cache["bytes"] = 0 if variant is None else (
        sum(e.size for e in _plan(variant)[0]) + _prewarm_bytes())
    return size


def _machine() -> None:
    """The machine's facts asked now, on the caller's thread — a start's,
    Try again's, a refused build's —, so that state(), which a page's stream
    reads on the event loop, never runs nvidia-smi there, nor a failure's
    word that nvidia-smi did not answer."""
    _driver()
    _tier()
    _download_bytes()


def _has_stack() -> bool:
    import hardware_profile
    return hardware_profile.resolve().models != "absent"


def _owed() -> Optional[str]:
    """What stage 2 owes this process, the owner's switch on: "take" — a
    stack it can import already, the switch off at its start —, "build" —
    no folder of this machine's stack passed its check —, "attach" — one
    did, and this process runs without it (the switch turned off and on
    again before it was taken, a start whose import of it failed) —, or
    None."""
    import hardware_profile
    if not applies() or not hardware_profile.models_switch():
        return None
    models = hardware_profile.resolve().models
    if models == "off":
        return "take"
    variant = _variant()
    if variant is None:
        return None
    from desktop.python_env import ml_dir
    _, name = _plan(variant)
    if not (_ml_state().get("ready") == name and (ml_dir() / name).is_dir()):
        return "build"
    return "attach" if models == "absent" else None


def wanted() -> bool:
    return _owed() is not None


def coming() -> bool:
    """Whether the models this node lacks are on their way in: what it WILL
    have, judged here alone (TILE-PENDING-1, B-556) — the pages show what
    needs the models in its place and unavailable for now where this is
    true, and hide it where it is not. From the start's first moment, before
    the stage's first word, to the attach, and for a stack that is ready and
    taken at the next start; never once the stage failed (its Try again
    makes it true again), with the owner's switch off, on a machine no stack
    exists for, or in an image. It asks the owner's switch of the database:
    a request's question, never the stage's own thread's — what that thread
    says (_tell) must not fail the install with the database down."""
    if not applies():
        return False
    with _lock:
        if _state.get("phase") == "failed":
            return False
    import hardware_profile
    from desktop import locks
    return (not hardware_profile.resolve().ml_available and locks.ml_variant(cuda=False) is not None
            and hardware_profile.models_switch())


def startup() -> None:
    """The backend's start, on a thread of its own (a leftover folder takes
    seconds to remove, nvidia-smi a moment to answer): what earlier runs
    left is cleared, then stage 2 starts where it has work."""
    if applies():
        threading.Thread(target=_startup, name="ml-stack-start", daemon=True).start()


def _startup() -> None:
    global _cleaning
    with _lock:
        _cleaning = True
    try:
        _machine()
        try:
            _clean_up()
        except OSError as e:
            # A file a scanner or an old process still holds: the next start
            # removes the rest, and this one's stage 2 goes on beside it
            logger.warning("The model stack's leftovers stay until the next start: %s", e)
    except Exception as e:
        # nvidia-smi that does not answer, a lock that does not read: said
        # where the row shows, with Try again, where the owner's switch asks
        # for the models — a turn-on that came meanwhile included. With the
        # switch off nothing is owed to fail: the log has it, and a turn-on
        # asks the machine again (switch_on)
        logger.exception("The model stack's start failed")
        import hardware_profile
        if hardware_profile.models_switch():
            _set(phase="failed", failure=_error(e))
        return
    finally:
        # A turn-on or Try again meanwhile started nothing (a build beside
        # the clean-up would lose its scratch to it): this start is theirs
        with _lock:
            _cleaning = False
    try:
        start()
    except Exception as e:
        logger.exception("The model stack's start failed")
        _set(phase="failed", failure=_error(e))


def start() -> bool:
    """Stage 2 now, where it has work and none runs. True when it started."""
    global _thread
    if not wanted():
        return False
    thread = _thread
    if thread is not None and thread.is_alive():
        if not _stop.is_set():
            return False
        thread.join()               # a stop on its way out (the switch off, then on)
    with _lock:
        if _closed or _cleaning or (_thread is not None and _thread.is_alive()):
            return False
        _stop.clear()
        _thread = threading.Thread(target=_run, name="ml-stack", daemon=True)
        _thread.start()
    return True


def try_again() -> bool:
    """The owner's "Try again" of a failed stage 2 (a new driver is read).
    Only of a failed one: the machine's facts are not cleared under a stage
    that runs. Where nothing is owed any more (the stack runs), nothing
    failed is said."""
    with _lock:
        if _state.get("phase") != "failed":
            return False
    _machine_cache.clear()
    try:
        _machine()
        if start():
            return True
        if not wanted():
            _set(phase="idle")
    except Exception as e:
        logger.exception("The model stack's Try again failed")
        _set(phase="failed", failure=_error(e))
    return False


def network_answers() -> None:
    """A word that the internet answers (seed_import.internet_answers): a
    stage whose download met no network is tried once more. No other failure
    is: a refused file, a full disk and a check that failed are as they were,
    and a stage the owner turned off owes nothing (switch_off)."""
    global _words, _unreached
    with _lock:
        _words += 1
        waits = _unreached and _state.get("phase") == "failed"
        _unreached = _unreached and not waits           # of two words together one tries
    if waits:
        _go_again()


def _go_again() -> None:
    failed = _thread

    def go() -> None:
        if failed is not None:
            failed.join()           # on its way out: no stage starts beside one
        try_again()
    threading.Thread(target=go, name="ml-stack-again", daemon=True).start()


def switch_on() -> None:
    """The owner turned the models on, on a launcher: a stack this process
    can import (the switch was off at its start) is taken now — his act
    waits for nothing —; where there is none, stage 2 runs and attaches it
    at its end. On the stage's own thread either way, which the node's stop
    waits for. What stops it before (nvidia-smi that does not answer) is
    said on the row, with Try again."""
    try:
        start()
    except Exception as e:
        logger.exception("The model stack's start failed")
        _set(phase="failed", failure=_error(e))


def switch_off() -> None:
    """The owner turned the models off: what runs ends (stop), and a failure
    of what he no longer asks for is no longer said — with it the row
    showed Try again in place of his switch."""
    stop()
    with _lock:
        failed = _state.get("phase") == "failed"
    if failed:
        _set(phase="idle")


def _error(e: BaseException) -> dict:
    """A failure no step names (a file Windows holds, a full disk mid-merge):
    said with its own words and logged with its traceback by the caller."""
    return {"kind": "error", "detail": f"{type(e).__name__}: {e}"[:300]}


def close() -> None:
    """The node stops for good: what runs ends (stop) and nothing begins
    after — a start still clearing leftovers would otherwise clear the stop
    and begin a download behind it. An attach past its import finishes its
    steps first, so the stops that follow (the enrichers') reach what it
    made; one before it makes nothing (attach)."""
    global _closed
    with _lock:
        _closed = True
    stop()
    with _attach_lock:
        pass


def stop() -> None:
    """The stage ends (the node stops, or the owner turned the models off):
    the download ends at its next chunk, a hold lets go, a running pip or
    check is ended; the next start goes on from there."""
    with _lock:
        _stop.set()
        proc = _proc
    from desktop.p2p import load_meter
    load_meter.listening.interrupt()
    if proc is not None and proc.poll() is None:
        proc.terminate()


def join() -> None:
    for thread in (_thread, _prewarm_thread):
        if thread is not None and thread.is_alive():
            thread.join()


def _clean_up() -> None:
    """What earlier runs left and no process holds at a start: the wheels
    once a folder passed its check, a merge's scratch, stage 1's wheels (a
    backend starts only once stage 1 is done), the folders no pointer names
    and none is building."""
    from desktop.python_env import ml_dir
    root = ml_dir()
    if not root.is_dir():
        return
    st = _ml_state()
    keep = {st.get("ready"), st.get("building")}
    on_path = {Path(p).resolve() for p in sys.path if p}
    for child in root.iterdir():
        if child.resolve() in on_path:
            continue
        if not child.is_dir():
            continue
        if child.name == "wheels":
            if st.get("ready") and not st.get("building"):
                shutil.rmtree(child)
        elif child.name == "tmp" or child.name not in keep:
            logger.info("Removing the model stack's leftover %s", child)
            shutil.rmtree(child)


def _hold(said: bool = True) -> None:
    """A pause in the music on this machine, said while waited for — not
    the pre-warm's, once the models are on: nothing is left to install."""
    from desktop.p2p import load_meter
    with _lock:
        before = dict(_state)

    def on_wait(waiting: bool) -> None:
        if waiting:
            _set(phase="waiting")
        else:
            _set(**before)

    load_meter.listening.hold(stop=_stop.is_set, on_wait=on_wait if said else None)
    if _stop.is_set():
        raise Stopped()


def _run_tool(args: list, timeout: float) -> subprocess.CompletedProcess:
    """A process of the runtime's (pip, the check), ended by stop()."""
    global _proc
    with _lock:
        if _stop.is_set():
            raise Stopped()
        _proc = subprocess.Popen(
            [sys.executable, "-I", *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            env=dict(os.environ, PIP_CONFIG_FILE=os.devnull),
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
    try:
        out, err = _proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _proc.kill()
        out, err = _proc.communicate()
    finally:
        proc, _proc = _proc, None
    if _stop.is_set():
        raise Stopped()
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)


def _open_to_the_account(laid: Path) -> None:
    """What pip laid out has the access of the folder it lies in. pip unpacks
    in a folder of tempfile's and moves it here, and on Windows a moved file
    keeps that folder's access: its owner's alone, which after a start as
    administrator are the Administrators — no ordinary start could import it."""
    if sys.platform != "win32":
        return
    result = subprocess.run(["icacls", str(laid), "/reset", "/T", "/C", "/Q"], capture_output=True,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode != 0:
        logger.warning("The access of %s stays as pip made it (icacls ended with %d): a start without this one's "
                       "rights may not read the packages", laid, result.returncode)


def _merge(src: Path, dst: Path) -> None:
    """`src`'s files moved into `dst`, file by file (a folder two wheels
    share — a namespace, the scripts — takes both; a file laid before a
    break is replaced): never a folder's rename, which Windows refuses while
    a scanner holds a file inside."""
    for root, _dirs, files in os.walk(src):
        target = dst / Path(root).relative_to(src)
        target.mkdir(parents=True, exist_ok=True)
        for name in files:
            os.replace(Path(root) / name, target / name)
    shutil.rmtree(src)


def _laid(st: dict, name: str) -> set:
    """The wheels of the folder `name` a build under way has laid in."""
    return set(st.get("laid", ())) if st.get("building") == name else set()


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


def _rest_bytes(entries: list, wheels: Path, laid: set) -> int:
    """What the stage has still to write: each wheel not laid in yet as it
    unpacks, with what its download lacks (a `.part` holds the rest), and the
    pre-warm set where this process has no stack yet."""
    rest = 0
    for e in entries:
        if e.filename in laid:
            continue
        # The `.part` first: a fetch that ends between the two reads renames
        # it to the wheel, never the other way
        held = _size(wheels / f"{e.filename}.part") or _size(wheels / e.filename)
        rest += e.unpacked + e.size - min(held, e.size)
    return rest + (0 if _has_stack() else _prewarm_bytes())


def to_write() -> int:
    """What this stage has still to write on the disk, for whoever else would
    fill it (dump_common.disk_budget): the first minutes of a launcher start its
    database's download beside it. Once the stack is attached, the models its
    pre-warm still fetches; 0 once those are in, once the stage failed, and
    where none is owed. A machine that does not answer (nvidia-smi) fails the
    stage's own start the same way: nothing will be written."""
    with _lock:
        done = _state.get("phase") == "done"
    if done:
        prewarm = _prewarm_thread
        return _prewarm_bytes() if prewarm is not None and prewarm.is_alive() else 0
    if not coming():
        return 0
    from desktop.python_env import ml_dir
    try:
        entries, name = _plan(_variant())
    except (OSError, subprocess.SubprocessError) as e:
        logger.warning("What the model stack still writes is not known: %s", e)
        return 0
    st = _ml_state()
    if st.get("ready") == name and (ml_dir() / name).is_dir():
        entries = []
    return _rest_bytes(entries, ml_dir() / "wheels", _laid(st, name))


def _price(entries: list, wheels: Path, laid: set) -> None:
    """Refused (Failed, kind disk) where the disk lacks what the rest takes."""
    from desktop.python_env import ml_dir
    need = MARGIN_BYTES + _rest_bytes(entries, wheels, laid)
    root = ml_dir()
    root.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(root).free
    if free < need:
        drive = os.path.splitdrive(str(root))[0] or None
        raise Failed({"kind": "disk", "need": need, "free": free, "where": drive})


def _check(folder: Path, variant: str) -> dict:
    """The ready check's answer: the stack imports from `folder` in a fresh
    process and runs one operation on the device the profile will use. It
    leaves the stack's imports warm for this process (bytecode written,
    libraries scanned)."""
    want = "cuda" if variant.endswith("cu126") else "mps" if sys.platform == "darwin" else "cpu"
    result = _run_tool(["-c", _CHECK, str(folder), want], _CHECK_TIMEOUT_S)
    if result.returncode != 0:
        last = (result.stderr.strip().splitlines() or ["the check ended with no word"])[-1]
        raise Failed({"kind": "check", "detail": last[:300]})
    answer = json.loads(result.stdout.strip().splitlines()[-1])
    if answer.get("busy"):
        # Out of the GPU's memory, or the GPU held: a moment's state, never
        # the CUDA build refused — Try again checks again
        raise Failed({"kind": "check", "detail": answer["busy"]}, busy=True)
    return answer


def _build(variant: str) -> Path:
    """`variant`'s stack laid into its folder and checked; its folder."""
    global _unreached
    from desktop import downloads
    from desktop.config_manager import flush_tree
    from desktop.python_env import ml_dir
    entries, name = _plan(variant)
    root = ml_dir()
    folder, wheels, tmp = root / name, root / "wheels", root / "tmp"
    st = _ml_state()
    if st.get("ready") == name and folder.is_dir():
        # It passed its check already: the processor's build this process
        # runs, met again when a new driver's CUDA build was refused too
        return folder
    laid = _laid(st, name)
    _price(entries, wheels, laid)
    if st.get("building") != name:
        st.update(building=name, variant=variant, laid=[])
        _write_state(st)

    rest = [e for e in entries if e.filename not in laid]
    _set(phase="downloading", done=0, total=sum(e.size for e in rest))
    try:
        downloads.fetch_wheels(rest, wheels, lambda done, total: _set(say=False, done=done),
                               stop=_stop)
    except downloads.Stopped:
        raise Stopped()
    except downloads.Refused as e:
        raise Failed({"kind": "refused", "detail": str(e)})
    except OSError as e:
        _unreached = downloads.met_no_network(e)
        raise Failed({"kind": "download", "detail": str(e)})

    for step, entry in enumerate(entries, 1):
        if entry.filename in laid:
            continue
        _set(phase="unpacking", step=step, steps=len(entries))
        _hold()
        wheel = wheels / entry.filename
        if downloads.sha256_of(wheel) != entry.sha256:
            wheel.unlink()
            raise Failed({"kind": "refused",
                          "detail": f"{entry.filename} changed on the disk after its download"})
        if tmp.exists():
            shutil.rmtree(tmp)
        result = _run_tool(["-m", "pip", "install", "--isolated", "--no-index", "--no-deps", "--no-compile",
                            "--no-warn-script-location", "--quiet", "--target", str(tmp), str(wheel)],
                           1800)
        if result.returncode != 0:
            last = (result.stderr.strip().splitlines() or ["pip failed"])[-1]
            raise Failed({"kind": "check", "detail": f"{entry.filename}: {last[:300]}"})
        _open_to_the_account(tmp)
        flush_tree(tmp)                     # before anything says it is laid
        _merge(tmp, folder)
        st["laid"].append(entry.filename)
        _write_state(st)

    _set(phase="checking")
    _hold()
    answer = _check(folder, variant)
    if answer.get("cuda") is False:
        driver = _driver()
        logger.warning("The CUDA build of PyTorch %s cannot use this GPU (NVIDIA driver %s%s): "
                       "installing the processor's build instead", answer["torch"], driver,
                       f"; {answer['cuda_error']}" if answer.get("cuda_error") else "")
        st.update(cuda_refused=driver or "unknown", cuda_refused_detail=answer.get("cuda_error"))
        st.pop("building")
        _write_state(st)
        _machine_cache.clear()
        _machine()
        from desktop import locks
        cpu = locks.ml_variant(cuda=False)
        # The refused build was never on a path: its 4–5 GB go before the
        # processor's build is priced, and its own wheels with them
        shutil.rmtree(folder)
        keep = {e.filename for e in _plan(cpu)[0]}
        for e in entries:
            if e.filename not in keep:
                (wheels / e.filename).unlink(missing_ok=True)
        return _build(cpu)
    logger.info("The model stack in %s passed its check (%s)", folder, answer)
    return folder


def _site() -> Path:
    """This runtime's site-packages, where the pointer lives."""
    return Path(sysconfig.get_path("purelib"))


def _run() -> None:
    global _unreached
    with _lock:
        _unreached, heard = False, _words
    try:
        try:
            _stage()
        except Failed as e:
            if e.failure["kind"] != "check" or e.busy or not _doubt():
                raise
            _stage()
    except Stopped:
        logger.info("The model stack's install stopped: its next start goes on from here")
        _set(phase="idle")
    except Failed as e:
        logger.warning("The model stack was not installed: %s", e)
        _set(phase="failed", failure=e.failure)
        with _lock:
            again = _unreached and _words != heard
            _unreached = _unreached and not again
        if again:
            _go_again()                     # a word that came while this one was out
    except Exception as e:
        # Said where the row shows, with Try again — a thread that died
        # here left "Installing…" on the page until the next start
        logger.exception("The model stack's install failed")
        _set(phase="failed", failure=_error(e))


def _doubt() -> bool:
    """A check that failed: whether wheels said to be laid are not as pip laid
    them. Those are laid again. Until 2026-12-29 a wheel was recorded before
    its files were on the disk, and a power cut just then left it so for
    good. It reads gigabytes: at a pause in the music."""
    from desktop.python_env import holed, ml_dir
    _hold()
    entries, name = _plan(_variant())
    st = _ml_state()
    laid = {e.filename for e in entries} if st.get("ready") == name else _laid(st, name)
    damaged = {e.filename for e in holed(ml_dir() / name, [e for e in entries if e.filename in laid])}
    if not damaged:
        return False
    logger.error("Damaged on the disk, and laid again: %s", ", ".join(sorted(damaged)))
    st.pop("ready", None)
    st.update(building=name, laid=sorted(laid - damaged))
    _write_state(st)
    return True


def _stage() -> None:
    from desktop.python_env import ml_dir, write_ml_pointer
    owed = _owed()
    if owed == "take":
        # The owner's act: the stack this process can import, now
        _take(None)
        return
    if owed == "build":
        folder = _build(_variant())
        st = _ml_state()
        st.update(ready=folder.name)
        st.pop("building", None)
        st.pop("laid", None)
        write_ml_pointer(_site(), folder)
        _write_state(st)
        if _has_stack():
            if not _held_elsewhere(folder):
                # The processor's build this process runs, met again: a
                # new driver's CUDA build was refused too (said on the row)
                _set(phase="idle")
                return
            # The process runs this release's stack already — the copy a
            # launcher from before the split left whole, the processor's
            # build beside a new driver's CUDA build: the next start takes this one
            _set(phase="done", attached=False)
            logger.info("The model stack is ready in %s: it runs from the next start", folder)
            return
    elif owed == "attach":
        folder = ml_dir() / _ml_state()["ready"]
        if _nameless(folder) and _doubt():
            return _stage()
    else:
        _set(phase="idle")
        return
    if _refusal(folder) is None:
        # The import waits for a pause in the music; an attach sure to be
        # refused waits for none (said at once: _take)
        _hold()
    _take(folder)


def _take(folder: Optional[Path]) -> None:
    """The attach, said, and the profile's pre-warm after it."""
    global _prewarm_thread
    try:
        profile = attach(folder)
    except RuntimeError as e:
        logger.warning("The model stack was not attached: %s", e)
        _set(phase="done", attached=False)
        return
    if profile.models == "off":
        # The owner turned the switch off while it was taken
        _set(phase="idle")
        return
    if profile.models == "absent":
        import hardware_profile
        raise Failed({"kind": "check", "detail": hardware_profile.not_loaded or "PyTorch did not load"})
    _set(phase="done", attached=True)
    import model_cache
    if model_cache.kept() and profile.prewarm_keys:
        _prewarm_thread = threading.Thread(target=_prewarm, args=(profile.prewarm_keys,),
                                           name="ml-stack-prewarm", daemon=True)
        _prewarm_thread.start()


# The pre-warm after an attach: a thread of its own, since a model's
# download takes minutes and the stage's thread is what a turn-on after a
# turn-off waits for (start); the node's stop waits for it (join, B-293)
_prewarm_thread: Optional[threading.Thread] = None


def _prewarm(keys: tuple) -> None:
    """The profile's pre-warm at a pause in the music, ended at a model's
    seam by the stage's stop (the node's, the switch turned off)."""
    import model_cache
    try:
        _hold(said=False)
    except Stopped:
        return
    model_cache.prewarm(keys, stop=_stop.is_set)


# Held from an attach's first decision to its last: close() waits on it
_attach_lock = threading.Lock()


def _import_torch() -> None:
    """torch in this process, and on CUDA its context: the ready check ran
    in a process of its own, and this one can still refuse (a paging file
    too small for the CUDA libraries, a context that does not come up).
    Refused, it is the check's failure, said — and the profile this process
    resolved stays as it was."""
    try:
        torch = importlib.import_module("torch")
        if torch.cuda.is_available():
            torch.cuda.mem_get_info()
    except Exception as e:
        said = f"{type(e).__name__}: {(str(e).splitlines() or [''])[0]}"[:300]
        busy = "out of memory" in str(e) or "busy or unavailable" in str(e)     # as _CHECK tells it
        raise Failed({"kind": "check", "detail": said}, busy=busy) from e


def _held_elsewhere(folder: Optional[Path]) -> list:
    """The stack's modules this process holds from anywhere but `folder`.
    None: the stack on the path this process started with, which is what
    any of them came from. An earlier attach's own import of torch from
    `folder` — its CUDA context refused, the switch turned off meanwhile —
    is no other stack: it is taken again."""
    if folder is None:
        return []
    root = folder.resolve()
    held = []
    for name in STACK:
        module = sys.modules.get(name)
        if module is None:
            continue
        where = getattr(module, "__file__", None)
        if where is None or not Path(where).resolve().is_relative_to(root):
            held.append(name)
    return held


def foreign(folder: Optional[Path] = None) -> dict:
    """The model stack's packages this process would import ({name:
    version}, `folder` joined to its path) where they make none of this
    release's stacks, whole — {} where they do, or where none is there. A
    stack runs only on the core it was resolved with (FIRST-RUN-1 P5): what
    an uninstall stage 1 could not finish left in site-packages (a file
    another program held) shadows the folder's packages on the path, and
    is never run; the next start removes it."""
    from desktop import locks
    stacks = locks.stack_partitions()
    names = {name for versions in stacks.values() for name in versions}
    path = [*sys.path, str(folder)] if folder is not None else sys.path
    # The path's folders as they are now (a folder this process just laid
    # in; a listing cached within the file system's clock tick)
    importlib.invalidate_caches()
    found = {}
    for dist in importlib.metadata.distributions(path=path):
        name = locks.canon(dist.metadata["Name"] or "")
        if name in names:
            found.setdefault(name, dist.version)
    if not found or any(found == versions for versions in stacks.values()):
        return {}
    return found


def _nameless(folder: Path) -> bool:
    """Whether a package in the stack's own folder no longer says its name:
    its METADATA is what a power cut left. The stack reads as an old copy's
    leftovers then (foreign), at every start."""
    importlib.invalidate_caches()
    return any(dist.metadata["Name"] is None for dist in importlib.metadata.distributions(path=[str(folder)]))


def _refusal(folder: Optional[Path]) -> Optional[str]:
    """Why this process cannot take `folder`'s stack now (attach), or None."""
    held = _held_elsewhere(folder)
    if held:
        return (f"the model stack is already in this process ({', '.join(held)}): "
                "it is used from the next start")
    left = foreign(folder)
    if left:
        return ("an old copy of the AI models is still in site-packages ("
                + ", ".join(f"{n} {v}" for n, v in sorted(left.items()))
                + "): the stack is taken at the next start, once stage 1 has removed it")
    return None


def attach(folder: Optional[Path]):
    """The model stack taken by this running process: `folder` joins its
    path (None: it is on the path already — site-packages, or the pointer's
    folder at a start whose switch was off), and every start-up decision the
    stack's absence made is made again (FIRST-RUN-1 § 3.4). It refuses
    (RuntimeError) a process that holds any of the stack from elsewhere —
    another stack: what it imported stays as it is —, and a path where an
    old copy's leftovers would shadow the stack (foreign): either is taken
    at the next start. A node that is stopping, or a stage the owner's
    switch stopped, makes nothing (Stopped) — torch is not imported for a
    switch that is off. The profile resolved again; the pre-warm is the
    caller's (_take)."""
    refused = _refusal(folder)
    if refused is not None:
        raise RuntimeError(refused)
    if _stop.is_set():
        raise Stopped()
    if folder is not None and str(folder) not in sys.path:
        sys.path.append(str(folder))
    importlib.invalidate_caches()
    _import_torch()

    import hardware_profile
    import model_cache
    from desktop.p2p import load_meter
    from routers import settings as settings_router
    with _attach_lock:
        if _closed:
            raise Stopped()
        profile = hardware_profile.resolve_again()
        if not profile.ml_available:
            logger.info("The model stack was not taken: models %s", profile.models)
            settings_router.notify_library_subscribers()
            return profile
        capped = hardware_profile.cap_torch_threads(profile)
        if capped:
            logger.info(f"torch CPU threads capped at {capped}")
        settings_router.write_searches_lyrics(profile)
        settings_router.quiet_changed()
        meter = load_meter.current()
        if meter is not None:
            meter.retier(profile.name)
        model_cache.set_kept(settings_router.models_kept())
        streaming_service = sys.modules.get("streaming.service")
        if streaming_service is not None:
            from config import settings
            streaming_service.restart_enrichers(settings)
        background_enrichment = sys.modules.get("background_enrichment")
        if background_enrichment is not None:
            background_enrichment.models_arrived()
            background_enrichment.wake("the AI models arrived")
        from reread import reread
        reread.resume()
        hqp_library = sys.modules.get("hqp_library")
        if hqp_library is not None:
            hqp_library.machine_changed()
    logger.info("The model stack attached: profile %s on %s", profile.name, profile.device)
    settings_router.notify_library_subscribers()
    return profile
