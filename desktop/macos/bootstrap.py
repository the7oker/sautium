"""
First-run bootstrapper for the macOS app bundle.

The bundle ships a private CPython (`Contents/Resources/runtime`) and a
snapshot of the tree (`Contents/Resources/payload`), and the app runs from
NEITHER. Both are installed into the data root the launcher already owns
(`~/.local/share/Sautium`), because the launcher writes inside its own tree —
`backend/mcp-windows.json`, `backend/data/.node_key`, the git updater — and an
app bundle is the wrong place for that: it is code-signed, lives in a shared
directory, and is replaced wholesale by the next DMG.

Running from a writable copy also keeps the launcher in the exact shape it was
written for: `python -m desktop`, `get_project_root()` = that copy,
`get_backend_python()` = `sys.executable` = the interpreter beside it. Nothing
in the launcher needs to know it was started from a bundle.

Stdlib only — the runtime this installs is where third-party code starts.
"""

import hashlib
import importlib.util
import json
import os
import platform
import queue
import shutil
import signal
import subprocess
import sys
import threading
import traceback
from pathlib import Path
from typing import Callable, Optional

RESOURCES = Path(__file__).resolve().parent
BUNDLED_RUNTIME = RESOURCES / "runtime"
PAYLOAD = RESOURCES / "payload"

# The tree is a git checkout, not a copy: the launcher already knows how to
# update one — fetch the signed releases, reset to the newest that verifies,
# reinstall changed requirements, run new migrations, restart the backend.
# The first checkout is a release too, verified by the payload's own code
# against the payload's own list of release keys (desktop/updater.py
# install-release); the bundled payload seeds an install that cannot reach
# GitHub or finds no release there. Once a clone exists, git owns the
# directory and the DMG stops touching it.
REPO_URL = "https://github.com/the7oker/sautium.git"
PAYLOAD_SIGNERS = PAYLOAD / "desktop" / "release_signers"

# backend/static/tokens.css — the app's first screen should already look like
# the app.
BG = "#1B1714"
SURFACE = "#2A2420"
DIVIDER = "#3A322C"
TEXT = "#EDE2D4"
MUTED = "#A69B8E"
DIM = "#6E665C"
AMBER = "#E8B06F"
AMBER_PRESS = "#D29A5B"
RED = "#C1564E"

UI_FONT = "Helvetica Neue"


def data_root() -> Path:
    """Mirrors desktop.config_manager.get_data_dir(): one root for config,
    pgdata, logs and the installed tree."""
    base = os.environ.get("XDG_DATA_HOME")
    return (Path(base) if base else Path.home() / ".local" / "share") / "Sautium"


ROOT = data_root()
APP_DIR = ROOT / "app"
# The interpreter is COPIED out of the bundle rather than run from it: a
# code-signed app may sit on read-only media, and anything running from inside
# it would bytecode-cache into the seal and break the signature.
#
# Packages go into that copy directly, with no venv in between. A venv looks
# like the tidy answer and is the wrong one here: this interpreter finds Tcl by
# its own location, so from a venv prefix Tk cannot find init.tcl, and copying
# the binary in instead (--copies) loses the @rpath to libpython. There is one
# interpreter on this machine and one set of packages for it; a layer that only
# separates them from each other buys nothing.
RUNTIME_DIR = ROOT / "runtime"
RUNTIME_PYTHON = RUNTIME_DIR / "bin" / "python3"
RUNTIME_STAMP = "runtime.version"
LEGACY_VENV = ROOT / "venv"
DEPS_MARKER = ROOT / ".launcher_deps_hash"
LOG_PATH = ROOT / "bootstrap.log"
# The bundle a clone was last reconciled with: a DMG that brings another one
# is a reinstall, and a reinstall moves the clone to the newest release the
# new payload's keys verify (see sync_payload).
PAYLOAD_SEEN = ROOT / ".payload_build"
# What git ignores under the folders an installer carries (.gitignore): the
# node's own, and a provider plugin its owner put there. A copy laid over
# another leaves it where it lies.
NODES_OWN = ("backend/data", "backend/streaming/providers", "backend/.cache", "backend/mcp-*.json",
             "backend/.hqp_atlas*", "backend/seed/*.json.gz")
DATA = APP_DIR / "backend" / "data"
DATA_ASIDE = ROOT / ".backend_data_stash"
# Sautium's own git, ffmpeg and ffprobe (desktop/macos_tools), beside the tree:
# the first clone runs that git, so a Mac needs neither Homebrew nor Apple's
# command line tools — whose /usr/bin/git stub would pop their installer.
TOOLS = ROOT / "tools"
GIT = TOOLS / "git" / "bin" / "git"


def log(line: str) -> None:
    ROOT.mkdir(parents=True, exist_ok=True)
    with LOG_PATH.open("a", encoding="utf-8") as fh:
        fh.write(line.rstrip("\n") + "\n")


def tools_first_on_path() -> None:
    """Every git this process and its children run is ours: the payload's
    updater here, the launcher after it (desktop.utils.repair_gui_path names
    the same folders)."""
    ours = [str(GIT.parent), str(TOOLS / "bin")]
    rest = [d for d in os.environ.get("PATH", "").split(os.pathsep) if d and d not in ours]
    os.environ["PATH"] = os.pathsep.join(ours + rest)


def one_launcher():
    """This process's hold on the data folder, not taken yet: the payload's
    desktop/one_launcher.py, by its path — the launcher this file starts asks
    for the same one."""
    spec = importlib.util.spec_from_file_location("one_launcher", PAYLOAD / "desktop" / "one_launcher.py")
    module = importlib.util.module_from_spec(spec)
    sys.dont_write_bytecode = True      # nothing may be written into the signed bundle
    spec.loader.exec_module(module)
    ROOT.mkdir(parents=True, exist_ok=True)
    return module.OneLauncher(ROOT)


def flush_tree(root: Path, names=None) -> None:
    """The payload's desktop/config_manager.flush_tree, by its path: this file
    imports nothing of the tree it lays."""
    spec = importlib.util.spec_from_file_location("config_manager", PAYLOAD / "desktop" / "config_manager.py")
    module = importlib.util.module_from_spec(spec)
    sys.dont_write_bytecode = True      # nothing may be written into the signed bundle
    spec.loader.exec_module(module)
    module.flush_tree(root, names)


def bundle_build_id() -> str:
    return (PAYLOAD / ".sautium_build").read_text(encoding="utf-8").strip()


def installed_build_id() -> str:
    marker = APP_DIR / ".sautium_build"
    if not marker.exists():
        return ""
    return marker.read_text(encoding="utf-8").strip()


def core_lock(tree: Path = APP_DIR) -> Path:
    """The lock whose core the shared runtime takes (desktop/locks.py): the
    backend's packages and the launcher's, resolved together at release time."""
    arch = "arm64" if platform.machine() == "arm64" else "x86_64"
    return tree / "backend" / "locks" / f"macos-{arch}.json"


def requirements_hash(tree: Path = APP_DIR) -> str:
    req = tree / "desktop" / "requirements.txt"
    return hashlib.sha256(req.read_bytes() + core_lock(tree).read_bytes()).hexdigest()


def runtime_current() -> bool:
    installed = RUNTIME_DIR / RUNTIME_STAMP
    if not RUNTIME_PYTHON.exists() or not installed.exists():
        return False
    return installed.read_text().strip() == (BUNDLED_RUNTIME / RUNTIME_STAMP).read_text().strip()


def head_born() -> bool:
    """Whether the checkout's HEAD names a commit: git writes it last, so a
    first checkout that was cut has files and no version."""
    git = APP_DIR / ".git"
    try:
        head = (git / "HEAD").read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return False
    if not head.startswith("ref: "):
        return bool(head)
    ref = head[len("ref: "):]
    packed = git / "packed-refs"
    return (git / ref).exists() or (packed.exists() and any(
        line.endswith(" " + ref) for line in packed.read_text(encoding="utf-8").splitlines()))


def tree_is_clone() -> bool:
    """A repository that got its files. One that was interrupted before is
    finished (settle_tree) or made again, never trusted."""
    return head_born() and (APP_DIR / "desktop" / "requirements.txt").exists()


def tree_cut() -> bool:
    """A git that moved the tree was cut — a power cut, a session's end in the
    middle of an update: its own lock, or the updater's mark (desktop/updater.py
    MOVE_MARK), is still there, and the files are of two versions. Not in a
    copy that was becoming a checkout (updater._adopt_copy): its files are the
    copy's until HEAD is named, and the launcher's next check begins again."""
    git = APP_DIR / ".git"
    if installed_build_id() and not head_born():
        return False
    return (git / "sautium-move").exists() or (git / "index.lock").exists()


def settle_tree(detail: Callable[[str], None], status: Callable[[str], None]) -> None:
    """The cut move finished or undone by the payload's updater, which needs
    no network for it. A first checkout it cannot finish is made again from
    nothing; a node's own tree that can be neither is an error said on the
    screen: nothing starts on files of two versions."""
    if not DEPS_MARKER.exists():
        install_deps(detail, PAYLOAD)
    install_tools(status)
    status("Finishing an update that was cut short…")
    try:
        run_streamed([RUNTIME_PYTHON, "-B", "-m", "desktop.updater", "settle", APP_DIR], detail, cwd=PAYLOAD)
    except RuntimeError as exc:
        if head_born():
            raise RuntimeError("An update was cut short, and Sautium's files are of two versions. Neither could be "
                               "put back whole. Free some disk space, then start Sautium again.") from exc
        log("the first checkout could not be finished — made again")
        shutil.rmtree(APP_DIR / ".git", ignore_errors=True)


def is_installed() -> bool:
    """True when the tree and its deps are in place for this runtime.

    A clone is current once this bundle has looked at it: from then on the
    launcher's own update path owns it, and a newer DMG never rolls it back
    to the snapshot it happens to carry.
    """
    if not runtime_current() or tree_cut() or DATA_ASIDE.exists():
        return False
    if tree_is_clone():
        if not clone_reconciled():
            return False
    elif installed_build_id() != bundle_build_id():
        return False
    return DEPS_MARKER.exists() and DEPS_MARKER.read_text().strip() == requirements_hash()


class Child:
    """The one process the setup runs at a time, ended with the window: the
    folder is let go of then, and a pip or a git left behind would write into
    what the next start lays there."""

    def __init__(self):
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self.over = False

    def start(self, cmd: list, **how) -> subprocess.Popen:
        with self._lock:
            if self.over:
                raise RuntimeError("the setup window was closed")
            self._proc = subprocess.Popen(cmd, **how)
            return self._proc

    def end(self) -> None:
        """What runs is ended with everything it started, and nothing more
        is started."""
        with self._lock:
            self.over = True
            proc = self._proc
        if proc is None or proc.poll() is not None:
            return
        log("the window was closed: what the setup runs is ended")
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:      # it ended by itself a moment ago
            return
        proc.wait()


CHILD = Child()


def run_streamed(cmd: list, report: Callable[[str], None], cwd: Optional[Path] = None,
                 ok: tuple = (0,)) -> int:
    """Run a subprocess, mirroring its output into the log and the UI; its
    exit code, which must be one of `ok`."""
    cmd = [str(part) for part in cmd]
    log(f"$ {' '.join(cmd)}")
    env = dict(os.environ)
    env["PYTHONNOUSERSITE"] = "1"
    proc = CHILD.start(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, bufsize=1, env=env, cwd=cwd,
        start_new_session=True,         # a process group of its own, which Child.end ends whole
    )
    for line in proc.stdout:
        line = line.rstrip()
        if line:
            log(line)
            report(line)
    if proc.wait() not in ok:
        raise RuntimeError(f"{Path(cmd[0]).name} failed (exit {proc.returncode}) — see {LOG_PATH}")
    return proc.returncode


def sync_payload(report: Callable[[str], None]) -> None:
    """Put the tree in place — as a clone when GitHub is reachable, from the
    bundle when it is not. After the first clone updates are the launcher's
    job; a new DMG over an existing clone is a reinstall (reconcile_clone)."""
    if tree_is_clone():
        reconcile_clone(report)
        return
    if not clone_tree(report):
        copy_payload(report)
        return
    PAYLOAD_SEEN.write_text(bundle_build_id())


def copy_payload(report: Callable[[str], None]) -> None:
    """The bundled snapshot over the tracked roots — and only those: what the
    launcher downloaded beside them stays. The stamp says the copy is whole:
    it goes first and is laid last."""
    report("Installing application files…")
    stamp = ".sautium_build"
    (APP_DIR / stamp).unlink(missing_ok=True)
    for entry in PAYLOAD.iterdir():
        if entry.name == stamp:
            continue
        if entry.is_dir():
            clear_copy(APP_DIR / entry.name)
            shutil.copytree(entry, APP_DIR / entry.name, symlinks=True, dirs_exist_ok=True)
        else:
            shutil.copy2(entry, APP_DIR / entry.name)
    flush_tree(APP_DIR, [path.relative_to(PAYLOAD) for path in PAYLOAD.rglob("*") if path.is_file()])
    shutil.copy2(PAYLOAD / stamp, APP_DIR / stamp)
    log(f"payload copied from the bundle: {bundle_build_id()}")


def lay_whole(source: Path, place: Path) -> None:
    """`source`'s copy in `place`, whole or not at all: beside it first, then
    renamed. Copied straight into place, a disk that filled left a runtime
    whose own stamp called it whole (until 2026-12-23), as a power cut did
    before its files were on the disk."""
    staging = place.with_name(place.name + ".new")
    shutil.rmtree(staging, ignore_errors=True)
    try:
        shutil.copytree(source, staging, symlinks=True)
        flush_tree(staging)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)      # its room is what the next try needs
        raise
    shutil.rmtree(place, ignore_errors=True)
    os.replace(staging, place)


def clear_copy(folder: Path) -> None:
    """The files of the copy before this one go: they would run beside the
    new ones (a migration taken back, say). NODES_OWN stays, in its place: a
    start cut here finds it there. So does what a link leads to elsewhere."""
    own = {path for pattern in NODES_OWN for path in APP_DIR.glob(pattern)}
    for parent, folders, files in os.walk(folder):
        folders[:] = [name for name in folders if Path(parent, name) not in own
                      and Path(parent, name).resolve().is_relative_to(folder.resolve())]
        for file in {Path(parent, name) for name in files} - own:
            file.unlink()


def give_data_back() -> None:
    """A bootstrap of 0.3.21 or before moved backend/data, which holds the
    peer surface's own node key, out of the way of a copy, and a start cut
    then left it there."""
    if DATA_ASIDE.exists():
        if DATA.exists():
            shutil.rmtree(DATA)
        DATA.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(DATA_ASIDE), str(DATA))


def install_tools(report: Callable[[str], None]) -> None:
    """Our tools at the payload's pin, when there are none: the payload's
    desktop.macos_tools on the installed runtime, which checks the archive
    against its digest before it is opened. From then on the launcher keeps
    them at its own tree's pin (db_init.ensure_media_tools). Raises on a
    failure."""
    if GIT.exists():
        return
    report("Downloading ffmpeg and git…")
    run_streamed([RUNTIME_PYTHON, "-B", "-m", "desktop.macos_tools", ROOT], report, cwd=PAYLOAD)


def clone_tree(report: Callable[[str], None]) -> bool:
    """Turn APP_DIR into a checkout of the newest signed release, in place:
    an earlier start that could not reach GitHub left the bundled copy there,
    and the launcher then filled it with what it downloads beside the tree
    (PostgreSQL, Node), which a fresh clone into an empty folder threw away
    (until 2026-12-26). init + fetch + checkout overwrites the tracked files;
    what the copy has under its own folders and the release has not goes
    (updater._clear_the_copy), and nothing else is touched.

    Not fatal: an install with no network, or none signed, still runs from
    the bundled copy."""
    APP_DIR.mkdir(parents=True, exist_ok=True)
    # Gone first, so no cut leaves the copy's stamp in a checkout; without a
    # checkout the copy is laid again, stamp and all.
    (APP_DIR / ".sautium_build").unlink(missing_ok=True)
    try:
        install_tools(report)
    except Exception as exc:
        log(f"no git ({exc}) — falling back to the bundled copy")
        return False
    report("Downloading the latest release…")
    # No terminal to answer a credential prompt: without this a repository that
    # stopped being public would hang the setup window forever instead of
    # falling back to the copy we already have.
    os.environ["GIT_TERMINAL_PROMPT"] = "0"
    try:
        run_streamed([GIT, "init", "--quiet", APP_DIR], report)
        run_streamed([GIT, "-C", APP_DIR, "config", "remote.origin.url", REPO_URL], report)
        checked_out = install_release(report)
    except Exception as exc:
        log(f"no release checked out ({exc}) — falling back to the bundled copy")
        checked_out = False
    if not checked_out:
        shutil.rmtree(APP_DIR / ".git", ignore_errors=True)
        return False
    log(f"cloned {REPO_URL} at its newest signed release")
    return True


def install_release(report: Callable[[str], None]) -> bool:
    """The payload's own updater, run on the installed runtime (whose packages
    the payload's requirements already put there): it chooses and verifies
    the release and checks it out in APP_DIR — this file is stdlib only, and
    the signature check needs `cryptography`. `-B`: nothing may be written
    into the signed bundle. Whether a release was checked out (exit 3: none
    to take); any other failure raises."""
    return run_streamed([RUNTIME_PYTHON, "-B", "-m", "desktop.updater", "install-release",
                         APP_DIR, PAYLOAD_SIGNERS], report, cwd=PAYLOAD, ok=(0, 3)) == 0


def clone_reconciled() -> bool:
    return PAYLOAD_SEEN.exists() and PAYLOAD_SEEN.read_text().strip() == bundle_build_id()


def reconcile_clone(report: Callable[[str], None]) -> None:
    """A bundle meets an existing clone once: a reinstall. The payload's
    updater moves the clone only if this DMG is newer than the release the
    clone holds (desktop/updater.py install_release) — the worker also runs
    over a clone for a stale package marker or a relaunch after an update,
    and an older DMG's list must never undo what the clone's own updater
    took. A failure is tried again at the next start."""
    if clone_reconciled():
        return
    try:
        install_release(report)
    except Exception as exc:
        log(f"reinstall over the clone failed ({exc}) — tried again at the next start")
        return
    PAYLOAD_SEEN.write_text(bundle_build_id())


def install_runtime(report: Callable[[str], None]) -> None:
    if runtime_current():
        return
    report("Installing the Python runtime…")
    # The packages live inside the runtime, so replacing it takes them with it.
    DEPS_MARKER.unlink(missing_ok=True)
    shutil.rmtree(LEGACY_VENV, ignore_errors=True)
    lay_whole(BUNDLED_RUNTIME, RUNTIME_DIR)
    log(f"runtime installed: {(RUNTIME_DIR / RUNTIME_STAMP).read_text().strip()}")


def pip_install(args: list, report: Callable[[str], None]) -> None:
    """pip's `install`, deaf to what the person set for their own pip
    (PIP_REQUIRE_VIRTUALENV, an index, --user). One that could not reach the
    packages ends by "No matching distribution found", as if there were none:
    that it did not connect it says before, once a try, and that is what is
    told. A try that failed once before another trouble (a full disk) is
    not."""
    said = []

    def heard(line: str) -> None:
        said.append(line)
        report(line)
    try:
        # Nothing it installs is to be run from the PATH: its advice to add the
        # scripts' folder there, a warning a package, is nobody's to follow
        run_streamed([RUNTIME_PYTHON, "-m", "pip", "install", "--isolated", "--disable-pip-version-check",
                      "--no-warn-script-location", *args], heard)
    except RuntimeError as exc:
        unanswered = any("Retrying (Retry(" in line for line in said)
        if unanswered and any("No matching distribution found" in line or "Max retries exceeded" in line
                              for line in said):
            raise RuntimeError("Sautium could not download what it runs on. Check the internet connection, "
                               "then start Sautium again.") from exc
        raise


def install_deps(report: Callable[[str], None], tree: Path = APP_DIR) -> None:
    """The launcher's packages, from `tree`'s requirements — the payload's
    before the first checkout (its updater verifies the release), the
    tree's own after it; the marker makes the second a no-op when the two
    files agree. It goes before pip and comes back once what pip laid is on
    the disk: where there is none pip was cut, and it calls installed what a
    power cut left as zeros, so every package is laid anew."""
    if DEPS_MARKER.exists() and DEPS_MARKER.read_text().strip() == requirements_hash(tree):
        return
    report("Installing launcher dependencies…")
    # At the versions of the release's lock: the backend lays in the rest of
    # its core at those (service_manager._ensure_backend_deps), into this
    # same runtime, and must find nothing of the launcher's to replace while
    # the launcher runs
    lock = json.loads(core_lock(tree).read_text(encoding="utf-8"))
    constraints = ROOT / ".launcher_constraints.txt"
    constraints.write_text("".join(f"{p['name']}=={p['version']}\n" for p in lock["packages"]
                                   if p["partition"] == "core"), encoding="utf-8")
    cut = not DEPS_MARKER.exists()
    before = "" if cut else DEPS_MARKER.read_text(encoding="utf-8")
    DEPS_MARKER.unlink(missing_ok=True)
    try:
        pip_install([*(["--ignore-installed"] if cut else []),
                     "-r", tree / "desktop" / "requirements.txt", "-c", constraints], report)
    except RuntimeError:
        if not cut and not CHILD.over:      # pip ended by itself: each package is whole, old or new
            flush_tree(RUNTIME_DIR)
            DEPS_MARKER.write_text(before, encoding="utf-8")
        raise
    flush_tree(RUNTIME_DIR)
    DEPS_MARKER.write_text(requirements_hash(tree))


def launch() -> None:
    """Replace this process with the launcher. Same PID, so LaunchServices
    keeps the Dock icon, the app name and the activation state."""
    os.chdir(APP_DIR)
    env = dict(os.environ)
    env["PYTHONNOUSERSITE"] = "1"
    # The launcher relaunches itself through here after an update, so a
    # changed desktop/requirements.txt is installed before the new code runs.
    env["SAUTIUM_BOOTSTRAP"] = str(Path(__file__).resolve())
    log(f"exec {RUNTIME_PYTHON} -m desktop")
    os.execve(str(RUNTIME_PYTHON), [str(RUNTIME_PYTHON), "-m", "desktop"], env)


# ================================================================
# UI
# ================================================================

import tkinter as tk   # noqa: E402  (kept below the headless helpers on purpose)


def _label(parent, text, *, color=TEXT, size=13, weight="normal", **kw):
    return tk.Label(parent, text=text, bg=kw.pop("bg", BG), fg=color,
                    font=(UI_FONT, size, weight), **kw)


def _button(parent, text, command, *, primary=False):
    """tk.Button ignores background colour under Aqua, so the buttons are
    labels that know how to be pressed."""
    bg = AMBER if primary else SURFACE
    fg = BG if primary else TEXT
    frame = tk.Frame(parent, bg=bg, highlightthickness=0 if primary else 1,
                     highlightbackground=DIVIDER)
    label = tk.Label(frame, text=text, bg=bg, fg=fg, font=(UI_FONT, 12),
                     padx=16, pady=7, cursor="pointinghand")
    label.pack()

    def press(_):
        pressed = AMBER_PRESS if primary else DIVIDER
        frame.configure(bg=pressed)
        label.configure(bg=pressed)

    def release(_):
        frame.configure(bg=bg)
        label.configure(bg=bg)
        command()

    for widget in (frame, label):
        widget.bind("<Button-1>", press)
        widget.bind("<ButtonRelease-1>", release)
    return frame


class ProgressBar(tk.Canvas):
    """Indeterminate sweep — pip gives no usable percentage and a fake one
    would be a lie."""

    WIDTH, HEIGHT, BLOCK = 480, 4, 140

    def __init__(self, parent):
        super().__init__(parent, width=self.WIDTH, height=self.HEIGHT,
                         bg=DIVIDER, highlightthickness=0)
        self._block = self.create_rectangle(0, 0, self.BLOCK, self.HEIGHT,
                                            fill=AMBER, width=0)
        self._x = -self.BLOCK
        self._running = False

    def start(self):
        if not self._running:
            self._running = True
            self._step()

    def stop(self):
        self._running = False

    def _step(self):
        if not self._running:
            return
        self._x += 6
        if self._x > self.WIDTH:
            self._x = -self.BLOCK
        self.coords(self._block, self._x, 0, self._x + self.BLOCK, self.HEIGHT)
        self.after(16, self._step)


class BootstrapWindow:
    def __init__(self, one):
        """`one`: this process's hold on the data folder, taken (main)."""
        self.one = one
        self.root = tk.Tk()
        self.root.title("Sautium")
        self.root.configure(bg=BG)
        self.root.geometry("560x420")
        self.root.resizable(False, False)
        # Cmd-Q ends the process inside Tcl, past main()'s last line
        self.root.createcommand("::tk::mac::Quit", self.root.destroy)
        self.events: queue.Queue = queue.Queue()

        self.body = tk.Frame(self.root, bg=BG)
        self.body.pack(fill="both", expand=True, padx=32, pady=28)

        _label(self.body, "Sautium.", color=AMBER, size=30, weight="bold").pack(anchor="w")
        self.subtitle = _label(self.body, "", color=MUTED, size=13)
        self.subtitle.pack(anchor="w", pady=(2, 0))

        self.content = tk.Frame(self.body, bg=BG)
        self.content.pack(fill="both", expand=True, pady=(24, 0))

        self.root.after(80, self._drain)

    # ---- plumbing ----

    def post(self, kind: str, payload=None):
        self.events.put((kind, payload))

    def _drain(self):
        while True:
            try:
                kind, payload = self.events.get_nowait()
            except queue.Empty:
                break
            handler = getattr(self, f"_on_{kind}", None)
            if handler:
                handler(payload)
        self.root.after(80, self._drain)

    def _clear(self):
        for child in self.content.winfo_children():
            child.destroy()

    # ---- screens ----

    def show_progress(self, subtitle: str):
        self.subtitle.configure(text=subtitle)
        self._clear()
        self.status = _label(self.content, "Starting…", size=14)
        self.status.pack(anchor="w")
        self.progress = ProgressBar(self.content)
        self.progress.pack(anchor="w", pady=(14, 18))
        self.progress.start()
        self.detail = tk.Text(self.content, height=9, bg=SURFACE, fg=DIM,
                              font=("Menlo", 10), relief="flat", wrap="none",
                              highlightthickness=0, padx=12, pady=10)
        self.detail.pack(fill="both", expand=True)
        self.detail.configure(state="disabled")

    def _on_status(self, text: str):
        self.status.configure(text=text)

    def _on_detail(self, text: str):
        self.detail.configure(state="normal")
        self.detail.insert("end", text + "\n")
        self.detail.see("end")
        self.detail.configure(state="disabled")

    def _on_show(self, _):
        """Sautium was started again: the one that runs comes forward."""
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def _on_done(self, _):
        self.one.let_go()       # the launcher asks for the folder as it starts
        launch()

    def _on_error(self, message: str):
        # This window only shows a message now: opened again, Sautium starts
        self.one.let_go()
        self.progress.stop()
        self.subtitle.configure(text="Setup failed")
        self._clear()
        _label(self.content, "Something went wrong", color=RED, size=16,
               weight="bold").pack(anchor="w")
        _label(self.content, message, color=MUTED, size=12, wraplength=480,
               justify="left").pack(anchor="w", pady=(8, 0))
        _label(self.content, str(LOG_PATH), color=DIM, size=11).pack(anchor="w", pady=(12, 0))
        row = tk.Frame(self.content, bg=BG)
        row.pack(anchor="w", pady=(20, 0))
        _button(row, "Open log", lambda: subprocess.run(["open", "-t", str(LOG_PATH)])
                ).pack(side="left")
        _button(row, "Quit", self.root.destroy, primary=True).pack(side="left", padx=(10, 0))

    def _on_volume_warning(self, _):
        self.subtitle.configure(text="Almost there")
        self._clear()
        _label(self.content, "Move Sautium to Applications", size=16,
               weight="bold").pack(anchor="w")
        _label(
            self.content,
            "Sautium is running from the disk image. Drag it onto the "
            "Applications folder in the window behind this one, eject the "
            "image, and open it from there.",
            color=MUTED, size=12, wraplength=480, justify="left",
        ).pack(anchor="w", pady=(8, 0))
        row = tk.Frame(self.content, bg=BG)
        row.pack(anchor="w", pady=(20, 0))
        _button(row, "Run from here anyway", self._ignore_volume).pack(side="left")
        _button(row, "Quit", self.root.destroy, primary=True).pack(side="left", padx=(10, 0))

    def _ignore_volume(self):
        self.show_progress("Setting up — this happens once.")
        start_worker(self)


def start_worker(window: BootstrapWindow) -> None:
    def work():
        try:
            # The runtime and the payload's packages first: the first checkout
            # is verified by the payload's code on that runtime, and our git
            # is fetched by it.
            detail = lambda line: window.post("detail", line)
            status = lambda text: window.post("status", text)
            install_runtime(status)
            # Over a clone the payload's packages are a reinstall's own step,
            # and a reinstall that cannot run (offline, say) waits for the
            # next start rather than keep a working clone from launching.
            if tree_cut():
                settle_tree(detail, status)
            if tree_is_clone():
                if not clone_reconciled():
                    try:
                        install_deps(detail, PAYLOAD)
                        install_tools(status)
                        reconcile_clone(status)
                    except Exception as exc:
                        log(f"the reinstall waits for the next start ({exc})")
            else:
                install_deps(detail, PAYLOAD)
                sync_payload(status)
            give_data_back()
            install_deps(detail)
            window.post("status", "Starting Sautium…")
            window.post("done", None)
        except Exception as exc:
            log(traceback.format_exc())
            window.post("error", str(exc))

    threading.Thread(target=work, daemon=True, name="bootstrap").start()


def main() -> None:
    if not PAYLOAD.exists() or not BUNDLED_RUNTIME.exists():
        sys.exit("bootstrap.py runs from inside Sautium.app, not on its own")

    tools_first_on_path()
    one = one_launcher()
    if not one.take():
        one.show_the_first()
        return
    try:
        installed = is_installed()
    except OSError as exc:
        # A half-written tree or runtime: there is no window yet to say so,
        # so the setup screen is where it gets said.
        log(f"state check failed ({exc}) — running setup")
        installed = False
    if installed:
        one.let_go()            # the launcher asks for the folder as it starts
        launch()   # never returns

    log(f"--- bootstrap {bundle_build_id()} ---")
    window = BootstrapWindow(one)
    one.watch(lambda: window.post("show"))
    if str(RESOURCES).startswith("/Volumes/"):
        window.subtitle.configure(text="")
        window.post("volume_warning", None)
    else:
        window.show_progress("Setting up — this happens once.")
        start_worker(window)
    window.root.mainloop()
    CHILD.end()


if __name__ == "__main__":
    main()
