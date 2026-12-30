"""
Download and manage embedded Python 3.12 for the backend.

PyTorch requires Python <=3.12, so we bundle an embedded Python
separately from whatever Python runs the launcher.
"""

import base64
import csv
import json
import logging
import os
import shutil
import subprocess
import sys
import sysconfig
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional, Callable

from desktop import locks
from desktop.config_manager import flush_tree, write_whole
from desktop.downloads import ARTIFACTS, fetch, sha256_of

logger = logging.getLogger(__name__)


def get_python_dir() -> Path:
    """Return the directory where embedded Python is installed."""
    from desktop.utils import get_project_root
    return get_project_root() / "python312"


PROJECT_PTH = "sautium-project.pth"


def _own_site() -> Optional[Path]:
    """The site-packages of the interpreter the backend runs on, where it is
    this install's alone: Windows' embedded one, or the runtime a Mac's
    bootstrap laid beside the tree. None for a developer's own Python."""
    python_dir = get_python_dir()
    if list(python_dir.glob("python*._pth")):
        site = python_dir / "Lib" / "site-packages"
        return site if site.is_dir() else None
    from desktop.config_manager import get_data_dir
    if Path(sys.prefix).resolve() == (get_data_dir() / "runtime").resolve():
        return Path(sysconfig.get_path("purelib"))
    return None


def ensure_project_pth() -> None:
    """Put the backend dir and the project root on the sys.path of the
    install's own interpreter. The embedded one's `python312._pth` pins the
    path to the interpreter's own dirs — the current directory and PYTHONPATH
    are ignored — so neither `python -m backup` run from backend/ nor the
    backend's own `desktop.*` imports resolve by themselves (the backend has
    ridden on routers/sync.py inserting the project root at import time); a
    .pth in site-packages is the one place it still takes extra paths from.
    On a Mac the launcher gives the backend PYTHONPATH, and a command typed by
    hand has none: every one of them ended on "No module named 'desktop'"
    (until 2026-12-26). Entries are relative to the site-packages dir, so the
    checkout can move. Idempotent."""
    site = _own_site()
    if site is None:
        return
    root = os.path.relpath(get_python_dir().parent, site)
    content = f"{os.path.join(root, 'backend')}\n{root}\n"
    path = site / PROJECT_PTH
    if not path.exists() or path.read_text(encoding="utf-8") != content:
        path.write_text(content, encoding="utf-8")
        logger.info("Wrote %s (backend + project root on the backend interpreter's sys.path)", path.name)


# The model stack lives beside the runtime, never in it (FIRST-RUN-1): the
# backend installs it in the background into ml/<its lock's hash>/
# (backend/ml_stack.py), and ml/state.json says which folder passed its
# ready check. A pointer in the runtime's site-packages names that folder:
# every process of the interpreter reads it at its start.
ML_PTH = "sautium-ml.pth"


def ml_dir() -> Path:
    from desktop.utils import get_project_root
    return get_project_root() / "ml"


def ml_state() -> dict:
    """What stage 2 wrote of itself, {} for nothing yet. A file that does not
    read (until 2026-12-29 it was renamed into place before it was on the
    disk) is nothing: the stack is laid in anew, where every start had ended
    here."""
    path = ml_dir() / "state.json"
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_bytes())
    except ValueError as e:
        logger.error("%s is damaged, and the model stack is laid in anew: %s", path, e)
        return {}


def write_ml_state(state: dict) -> None:
    folder = ml_dir()
    folder.mkdir(parents=True, exist_ok=True)
    write_whole(folder / "state.json", json.dumps(state, indent=1).encode("utf-8"), mode=0o644)


def write_ml_pointer(site: Path, folder: Optional[Path]) -> None:
    """The pointer naming `folder` (None: no pointer), replaced in one step —
    a file rename, atomic on NTFS and APFS whatever is open inside the
    folder, where a folder's rename is refused while anything in it is."""
    pointer = site / ML_PTH
    if folder is None:
        pointer.unlink(missing_ok=True)
        return
    line = f"{folder}\n"
    if pointer.exists() and pointer.read_text(encoding="utf-8") == line:
        return
    write_whole(pointer, line.encode("utf-8"), mode=0o644)


def dist_info(folder: Path, name: str, version: str) -> Optional[Path]:
    """Where `folder` (a site-packages, a model stack's folder) says it holds
    the package `name` at `version`: read off the folder's name, for what is
    inside may be what a power cut left of it."""
    for found in folder.glob("*.dist-info"):
        called, _, at = found.name[:-len(".dist-info")].rpartition("-")
        if locks.canon(called) == locks.canon(name) and at == version:
            return found
    return None


def _record(info: Path) -> list:
    """[(file, its digest or "")] of an installed package's RECORD, the files
    from the folder it is laid in; none where the RECORD does not read."""
    try:
        text = (info / "RECORD").read_text(encoding="utf-8")
        return [(row[0], row[1]) for row in csv.reader(text.splitlines()) if row]
    except (FileNotFoundError, UnicodeDecodeError, csv.Error, IndexError):
        return []


def flush_packages(folder: Path, wanted) -> None:
    """The files of the packages `wanted` (locks.Entry) in `folder`, by their
    RECORDs, onto the disk: before anything says they are laid in."""
    infos = [dist_info(folder, e.name, e.version) for e in wanted]
    flush_tree(folder, [name for info in infos if info is not None for name, _ in _record(info)])


def holed(folder: Path, wanted) -> list:
    """Those of the packages `wanted` that `folder` does not hold as their
    wheels laid them: each file against the digest its RECORD gives, for the
    import finds a file full of zeros and pip calls the package installed."""
    def whole(entry) -> bool:
        info = dist_info(folder, entry.name, entry.version)
        files = _record(info) if info is not None else []
        for name, digest in files:
            kind, _, expected = digest.partition("=")
            if kind != "sha256" or name.startswith(".."):
                continue            # the RECORD itself; a script, which pip lays elsewhere under --target
            try:
                found = bytes.fromhex(sha256_of(folder / name))
            except FileNotFoundError:
                return False
            if base64.urlsafe_b64encode(found).rstrip(b"=").decode() != expected:
                return False
        return bool(files)

    with ThreadPoolExecutor(max_workers=4, thread_name_prefix="holed") as pool:
        return [entry for entry, is_whole in zip(wanted, pool.map(whole, wanted)) if not is_whole]


def ensure_ml_pth(site: Path, names) -> Optional[Path]:
    """The model stack's folder named by the pointer in `site` (the backend
    runtime's site-packages), or None where no folder passed its check or
    the one that did was resolved with another core: a stack runs only on
    the core it was resolved with, so a folder whose name is none of `names`
    (this release's stacks, locks.stack_partitions) loses its pointer — the
    node starts without it, and stage 2 lays in this release's stack and
    attaches it live (FIRST-RUN-1 P5). The pointer is written again where a
    runtime was replaced (a Mac's, copied afresh on a new release)."""
    ready = ml_state().get("ready")
    folder = ml_dir() / ready if ready else None
    if folder is None or not folder.is_dir() or ready not in names:
        if (site / ML_PTH).exists():
            if folder is not None and folder.is_dir():
                logger.info("The model stack in %s was resolved with another core: this start "
                            "runs without it until this release's stack is attached", folder)
            else:
                logger.warning("The model stack's folder %s is gone: its pointer is removed", folder)
        write_ml_pointer(site, None)
        return None
    write_ml_pointer(site, folder)
    return folder


def get_backend_python() -> str:
    """Return path to the Python executable for the backend.

    Falls back to sys.executable if embedded Python is not available
    (e.g., on Linux/macOS where system Python 3.12 may be fine).
    """
    if sys.platform == "win32":
        exe = get_python_dir() / "python.exe"
        if exe.exists():
            return str(exe)
    return sys.executable


def is_python_ready() -> bool:
    """Check if embedded Python is downloaded and pip is available."""
    python_dir = get_python_dir()
    python_exe = python_dir / "python.exe"
    if not python_exe.exists():
        return False
    # Check pip is installed
    pip_marker = python_dir / "Lib" / "site-packages" / "pip"
    return pip_marker.exists()


# Written last into a runtime that is being built: it is whole, and only its
# rename into place is left
_WHOLE = "sautium-whole"


def download_embedded_python(progress_cb: Optional[Callable] = None) -> bool:
    """Embedded Python 3.12 for Windows with pip in it, whole or not at all:
    built beside its place and renamed into it. Unpacked in place, a disk
    that filled left a python.exe without its library, which every later
    start took for the runtime (until 2026-12-23)."""
    if is_python_ready():
        logger.info("Embedded Python 3.12 already present")
        return True
    python_dir = get_python_dir()
    staging = python_dir.with_name(python_dir.name + ".new")
    try:
        if not (staging / _WHOLE).exists():
            if staging.exists():
                shutil.rmtree(staging)
            _unpack_python(staging, progress_cb)
            if progress_cb:
                progress_cb("Installing pip...")
            if not _install_pip(staging, progress_cb):
                return False
            flush_tree(staging)
            (staging / _WHOLE).write_text("")
        if python_dir.exists():
            shutil.rmtree(python_dir)       # half a runtime, or one without its pip
        os.replace(staging, python_dir)
        ensure_project_pth()
    except Exception as e:
        logger.error(f"Failed to set up Python 3.12: {e}")
        if progress_cb:
            progress_cb(f"Python 3.12 setup failed: {e}")
        return False
    logger.info(f"Python 3.12 installed in {python_dir}")
    if progress_cb:
        progress_cb("Python 3.12 ready!")
    return True


def _unpack_python(folder: Path, progress_cb: Optional[Callable]) -> None:
    """The embeddable package in `folder`, its site-packages enabled."""
    if progress_cb:
        progress_cb("Downloading Python 3.12 (~15 MB)...")

    def _progress(done, total):
        if total > 0 and progress_cb:
            pct = min(100, done * 100 // total)
            progress_cb(f"Downloading Python 3.12... {done // (1024 * 1024)}/"
                        f"{total // (1024 * 1024)} MB ({pct}%)")

    zip_path = folder.parent / "_python_download.zip"
    try:
        fetch("python", zip_path, _progress)
        if progress_cb:
            progress_cb("Extracting Python 3.12...")
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(str(folder))
    finally:
        zip_path.unlink(missing_ok=True)
    _enable_site_packages(folder)


def _enable_site_packages(python_dir: Path) -> None:
    """Uncomment 'import site' in the ._pth file to enable pip/packages."""
    pth_files = list(python_dir.glob("python*._pth"))
    if not pth_files:
        logger.warning("No ._pth file found in Python directory")
        return

    pth_file = pth_files[0]
    content = pth_file.read_text(encoding="utf-8")

    if "#import site" in content:
        content = content.replace("#import site", "import site")
        # Also add Lib/site-packages path
        if "Lib\\site-packages" not in content:
            content += "\nLib\\site-packages\n"
        pth_file.write_text(content, encoding="utf-8")
        logger.info(f"Enabled site-packages in {pth_file.name}")
    elif "import site" in content:
        logger.info("site-packages already enabled")


# pip run out of its own wheel, installing that wheel with no index. Its main
# is called from -c: started as `<wheel>/pip`, pip on Windows refuses to
# modify itself unless run as `-m pip`, which the embedded interpreter cannot
# do before pip is installed (its ._pth ignores PYTHONPATH).
_PIP_FROM_WHEEL = ("import sys; sys.path.insert(0, sys.argv[1]); "
                   "from pip._internal.cli.main import main; "
                   "sys.exit(main(['install', '--isolated', '--no-index', '--quiet', '--disable-pip-version-check', "
                   "'--no-warn-script-location', sys.argv[1]]))")


# pip that imports nothing of the site-packages it installs into but itself:
# its vendored rich imports `attr`, its urllib3 `brotli`, where they find
# them, and one that a power cut left full of zeros is a SyntaxError there,
# not a missing package: pip ended by it at every start (POWER-CUT-1). The
# packages' metadata stays in its sight.
PIP_ALONE = """
import os, sys, sysconfig
from importlib.machinery import PathFinder

site = os.path.join(os.path.normcase(sysconfig.get_path("purelib")), "")


class Alone:
    @staticmethod
    def find_spec(name, path=None, target=None):
        if path is None and name != "pip":
            spec = PathFinder.find_spec(name)
            if spec is not None and any(os.path.normcase(where).startswith(site) for where in
                                        [spec.origin or "", *(spec.submodule_search_locations or ())]):
                raise ModuleNotFoundError(f"No module named {name!r}", name=name)


sys.meta_path.insert(sys.meta_path.index(PathFinder), Alone)
from pip._internal.cli.main import main
sys.exit(main(sys.argv[1:]))
"""


def _install_pip(python_dir: Path, progress_cb: Optional[Callable] = None) -> bool:
    """Install pip from its own wheel, the one this release pins."""
    python_exe = python_dir / "python.exe"
    # pip takes a wheel only under its own name: name-version-tags.whl
    wheel = python_dir / ARTIFACTS["pip"].url.rsplit("/", 1)[1]

    # Check if pip already works
    check = subprocess.run(
        [str(python_exe), "-m", "pip", "--version"],
        capture_output=True, text=True,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    )
    if check.returncode == 0:
        logger.info(f"pip already installed: {check.stdout.strip()}")
        return True

    try:
        if progress_cb:
            progress_cb("Downloading pip...")

        fetch("pip", wheel)

        if progress_cb:
            progress_cb("Installing pip (may take a minute)...")

        kwargs = {"capture_output": True, "text": True, "timeout": 300}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

        result = subprocess.run([str(python_exe), "-c", _PIP_FROM_WHEEL, str(wheel)], **kwargs)

        if result.returncode != 0:
            logger.error(f"pip install from its wheel failed: {result.stderr[:500]}")
            return False

        logger.info("pip installed successfully")
        return True

    except Exception as e:
        logger.error(f"Failed to install pip: {e}")
        return False

    finally:
        wheel.unlink(missing_ok=True)
