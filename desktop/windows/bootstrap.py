r"""
First-run bootstrapper for the Windows install.

Setup puts three things in %LOCALAPPDATA%\Programs\Sautium — a private CPython
(`runtime\`), a MinGit (`git\`) and a snapshot of the tree (`payload\`) — and
Sautium runs from only the first. The tree is cloned into the launcher's data
root (%LOCALAPPDATA%\Sautium\app), because the launcher writes inside its own
tree — `backend\mcp-windows.json`, the node key under `backend\data`, the
PostgreSQL, Python and audio tools it downloads beside itself, the git updater
— and the installed folder is replaced wholesale by the next Setup.exe.

The runtime is used where it lies: a per-user install is the user's own
folder, so pip may put the launcher's packages into it, and Setup wipes and
re-lays it on upgrade (the dependency marker lives inside it for that reason).
Running the tree from a writable copy keeps the launcher in the exact shape it
was written for — `python -m desktop`, `get_project_root()` = the clone —
with everything under it provisioned by the launcher on first start, as on the
maintainer's own checkout. Nothing in the launcher needs to know it was
started from an installer.

Stdlib only — the runtime this prepares is where third-party code starts.
"""

import ctypes
import hashlib
import importlib.util
import os
import queue
import shutil
import stat
import subprocess
import sys
import threading
import traceback
from pathlib import Path
from typing import Callable, Optional

HERE = Path(__file__).resolve().parent
RUNTIME_DIR = HERE / "runtime"
RUNTIME_PYTHON = RUNTIME_DIR / "python.exe"     # pip runs on the console interpreter
LAUNCHER_EXE = RUNTIME_DIR / "Sautium.exe"      # the runtime's pythonw under the app's name
RUNTIME_STAMP = RUNTIME_DIR / "runtime.version"
# Inside the runtime on purpose: an upgrade replaces the runtime folder whole
# (sautium.iss [InstallDelete]), and the packages the marker vouches for go
# with it.
DEPS_MARKER = RUNTIME_DIR / ".launcher_deps"
GIT_DIR = HERE / "git"
GIT = GIT_DIR / "cmd" / "git.exe"
PAYLOAD = HERE / "payload"
ICON = HERE / "Sautium.ico"

# The tree is a git checkout, not a copy: the launcher already knows how to
# update one — fetch the signed releases, reset to the newest that verifies,
# run new migrations, restart the backend. The first checkout is a release
# too, verified by the payload's own code against the payload's own list of
# release keys (desktop/updater.py install-release); the bundled payload
# seeds an install that cannot reach GitHub or finds no release there. Once a
# clone exists, git owns the directory and Setup stops touching it.
REPO_URL = "https://github.com/the7oker/sautium.git"
PAYLOAD_SIGNERS = PAYLOAD / "desktop" / "release_signers"

# Shared with the launcher (desktop/utils.py) and the installer
# (desktop/installer/sautium.iss): the shortcut's AppUserModelID groups its
# taskbar button with the running window, and AppMutex is what Setup and
# Uninstall wait on before touching the runtime.
APP_USER_MODEL_ID = "Sautium.Launcher"
APP_MUTEX = "SautiumLauncher"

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

UI_FONT = "Segoe UI"
MONO_FONT = "Consolas"


def data_root() -> Path:
    """Mirrors desktop.config_manager.get_data_dir(): one root for pgdata,
    logs, downloaded components and the installed tree."""
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "Sautium"


ROOT = data_root()
APP_DIR = ROOT / "app"
LOG_PATH = ROOT / "bootstrap.log"
# The bundle a clone was last reconciled with: a Setup that brings another
# one is a reinstall, and a reinstall moves the clone to the newest release
# the new payload's keys verify (see sync_payload).
PAYLOAD_SEEN = ROOT / ".payload_build"
# What git ignores under the folders an installer carries (.gitignore): the
# node's own, and a provider plugin its owner put there. A copy laid over
# another leaves it where it lies.
NODES_OWN = ("backend/data", "backend/streaming/providers", "backend/.cache", "backend/mcp-*.json",
             "backend/.hqp_atlas*", "backend/seed/*.json.gz")
DATA = APP_DIR / "backend" / "data"
DATA_ASIDE = ROOT / ".backend_data_stash"

_mutex = None


def log(line: str) -> None:
    ROOT.mkdir(parents=True, exist_ok=True)
    with LOG_PATH.open("a", encoding="utf-8") as fh:
        fh.write(line.rstrip("\n") + "\n")


def claim_app_identity() -> None:
    global _mutex
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    _mutex = ctypes.windll.kernel32.CreateMutexW(None, False, APP_MUTEX)


def one_launcher():
    """This process's hold on the data folder, not taken yet: the payload's
    desktop/one_launcher.py, by its path — the launcher this file starts asks
    for the same one."""
    spec = importlib.util.spec_from_file_location("one_launcher", PAYLOAD / "desktop" / "one_launcher.py")
    module = importlib.util.module_from_spec(spec)
    sys.dont_write_bytecode = True      # nothing of ours in the installed folder
    spec.loader.exec_module(module)
    ROOT.mkdir(parents=True, exist_ok=True)
    return module.OneLauncher(ROOT)


def flush_tree(root: Path, names=None) -> None:
    """The payload's desktop/config_manager.flush_tree, by its path: this file
    imports nothing of the tree it lays."""
    spec = importlib.util.spec_from_file_location("config_manager", PAYLOAD / "desktop" / "config_manager.py")
    module = importlib.util.module_from_spec(spec)
    sys.dont_write_bytecode = True      # nothing of ours in the installed folder
    spec.loader.exec_module(module)
    module.flush_tree(root, names)


def git_env() -> dict:
    """The bundled git, deaf to the machine: no system config (MinGit's own
    would switch on autocrlf and the credential manager, and pull in a Git
    for Windows installed beside it), and no prompts — a repository that
    stopped being public must fail fast, not hang a window nobody can type
    into."""
    env = dict(os.environ)
    env["PATH"] = str(GIT_DIR / "cmd") + os.pathsep + env.get("PATH", "")
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    return env


def launcher_env() -> dict:
    env = git_env()
    # Our interpreter, nobody else's packages: a Python the user installed for
    # themselves may leave a user site-packages, PYTHONPATH or PYTHONHOME
    # behind, and any of them would reach into this one.
    env["PYTHONNOUSERSITE"] = "1"
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    # The launcher relaunches itself through here after an update, so a
    # changed desktop/requirements.txt is installed before the new code runs.
    env["SAUTIUM_BOOTSTRAP"] = str(Path(__file__).resolve())
    return env


def bundle_build_id() -> str:
    return (PAYLOAD / ".sautium_build").read_text(encoding="utf-8").strip()


def installed_build_id() -> str:
    marker = APP_DIR / ".sautium_build"
    if not marker.exists():
        return ""
    return marker.read_text(encoding="utf-8").strip()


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
    status("Finishing an update that was cut short…")
    try:
        run_streamed([RUNTIME_PYTHON, "-B", "-m", "desktop.updater", "settle", APP_DIR], detail, launcher_env(), cwd=PAYLOAD)
    except RuntimeError as exc:
        if head_born():
            raise RuntimeError("An update was cut short, and Sautium's files are of two versions. Neither could be "
                               "put back whole. Free some disk space, then start Sautium again.") from exc
        log("the first checkout could not be finished — made again")
        remove_tree(APP_DIR / ".git")


def tree_current() -> bool:
    """A clone is current once this bundle has looked at it: from then on the
    launcher's own update path owns it, and a newer Setup never rolls it back
    to the snapshot it happens to carry."""
    if tree_is_clone():
        return clone_reconciled()
    return installed_build_id() == bundle_build_id()


def deps_key(tree: Path = APP_DIR) -> str:
    """What the marker must say: this runtime, these requirements."""
    requirements = tree / "desktop" / "requirements.txt"
    return (f"{RUNTIME_STAMP.read_text(encoding='utf-8').strip()} "
            f"{hashlib.sha256(requirements.read_bytes()).hexdigest()}")


def deps_current(tree: Path = APP_DIR) -> bool:
    return DEPS_MARKER.exists() and DEPS_MARKER.read_text(encoding="utf-8").strip() == deps_key(tree)


def is_installed() -> bool:
    return not tree_cut() and not DATA_ASIDE.exists() and tree_current() and deps_current()


def remove_tree(path: Path) -> None:
    """rmtree that gets past git's read-only objects — ignore_errors would
    leave a half-deleted .git behind and the next start would take it for a
    clone."""
    def unlock(func, target, _exc):
        os.chmod(target, stat.S_IWRITE)
        func(target)
    if path.exists():
        shutil.rmtree(path, onexc=unlock)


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
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True,
                       creationflags=subprocess.CREATE_NO_WINDOW)
        proc.wait()


CHILD = Child()


def run_streamed(cmd: list, report: Callable[[str], None], env: dict,
                 cwd: Optional[Path] = None, ok: tuple = (0,)) -> int:
    """Run a subprocess, mirroring its output into the log and the UI; its
    exit code, which must be one of `ok`."""
    cmd = [str(part) for part in cmd]
    log(f"$ {' '.join(cmd)}")
    # A Python of ours prints into a pipe in the machine's code page: a path
    # through a home folder of another alphabet reached the window as U+FFFD
    env = {**env, "PYTHONIOENCODING": "utf-8"}
    proc = CHILD.start(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", bufsize=1, env=env, cwd=cwd,
        creationflags=subprocess.CREATE_NO_WINDOW,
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
    job; a new installer over an existing clone is a reinstall (reconcile_clone)."""
    if tree_is_clone():
        reconcile_clone(report)
        return
    if not clone_tree(report):
        copy_payload(report)
        return
    PAYLOAD_SEEN.write_text(bundle_build_id(), encoding="utf-8")


def install_release(report: Callable[[str], None]) -> bool:
    """The payload's own updater, run on the runtime (whose packages the
    payload's requirements already put there): it chooses and verifies the
    release and checks it out in APP_DIR — this file is stdlib only, and the
    signature check needs `cryptography`. `-B`: no bytecode written into the
    installed folder. Whether a release was checked out (exit 3: none to
    take); any other failure raises."""
    return run_streamed([RUNTIME_PYTHON, "-B", "-m", "desktop.updater", "install-release",
                         APP_DIR, PAYLOAD_SIGNERS], report, launcher_env(), cwd=PAYLOAD, ok=(0, 3)) == 0


def clone_tree(report: Callable[[str], None]) -> bool:
    """Turn APP_DIR into a checkout of the newest signed release, in place.
    Not `git clone`: the folder is rarely empty — an earlier start that could
    not reach GitHub left the bundled copy here, and the launcher then filled
    it with the PostgreSQL, Python and audio tools it downloads beside the
    tree, which a fresh clone into an empty folder would throw away. init +
    fetch + checkout overwrites the tracked files; what the copy has under its
    own folders and the release has not goes (updater._clear_the_copy), and
    nothing else is touched.

    Not fatal: an install with no network, or none signed, runs from the
    bundled copy."""
    report("Downloading the latest release…")
    APP_DIR.mkdir(parents=True, exist_ok=True)
    # The copy's stamp would tell the launcher it is a packaged tree that
    # cannot pull. Gone first, so no cut leaves it in a checkout; without a
    # checkout the copy is laid again, stamp and all.
    (APP_DIR / ".sautium_build").unlink(missing_ok=True)
    env = git_env()
    try:
        # config rather than `remote add`: re-runnable over a repository an
        # interrupted attempt left behind.
        run_streamed([GIT, "-C", APP_DIR, "init", "--quiet"], report, env)
        run_streamed([GIT, "-C", APP_DIR, "config", "remote.origin.url", REPO_URL], report, env)
        checked_out = install_release(report)
    except Exception as exc:
        log(f"no release checked out ({exc}) — falling back to the bundled copy")
        checked_out = False
    if not checked_out:
        remove_tree(APP_DIR / ".git")
        return False
    log(f"cloned {REPO_URL} at its newest signed release")
    return True


def clone_reconciled() -> bool:
    return PAYLOAD_SEEN.exists() and PAYLOAD_SEEN.read_text(encoding="utf-8").strip() == bundle_build_id()


def reconcile_clone(report: Callable[[str], None]) -> None:
    """A bundle meets an existing clone once: a reinstall. The payload's
    updater moves the clone only if this installer is newer than the release
    the clone holds (desktop/updater.py install_release) — the worker also
    runs over a clone for a stale package marker or a relaunch after an
    update, and an older installer's list must never undo what the clone's
    own updater took. A failure is tried again at the next start."""
    if clone_reconciled():
        return
    try:
        install_release(report)
    except Exception as exc:
        log(f"reinstall over the clone failed ({exc}) — tried again at the next start")
        return
    PAYLOAD_SEEN.write_text(bundle_build_id(), encoding="utf-8")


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
        target = APP_DIR / entry.name
        if entry.is_dir():
            clear_copy(target)
            shutil.copytree(entry, target, dirs_exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(entry, target)
    flush_tree(APP_DIR, [path.relative_to(PAYLOAD) for path in PAYLOAD.rglob("*") if path.is_file()])
    shutil.copy2(PAYLOAD / stamp, APP_DIR / stamp)
    log(f"payload copied from the bundle: {bundle_build_id()}")


def clear_copy(folder: Path) -> None:
    """The files of the copy before this one go: they would run beside the
    new ones (a migration taken back, say). NODES_OWN stays, in its place: a
    start cut here finds it there. So does what a link leads to.
    os.walk takes a junction for a folder and goes in."""
    own = {path for pattern in NODES_OWN for path in APP_DIR.glob(pattern)}
    for parent, folders, files in os.walk(folder):
        folders[:] = [name for name in folders if Path(parent, name) not in own
                      and Path(parent, name).resolve().is_relative_to(folder.resolve())]
        for file in {Path(parent, name) for name in files} - own:
            try:
                file.unlink()
            except PermissionError:         # a read-only one
                os.chmod(file, stat.S_IWRITE)
                file.unlink()


def give_data_back() -> None:
    """A bootstrap of 0.3.21 or before moved backend/data, which holds the
    peer surface's own node key, out of the way of a copy, and a start cut
    then left it there."""
    if DATA_ASIDE.exists():
        remove_tree(DATA)
        DATA.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(DATA_ASIDE), str(DATA))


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
                      "--no-warn-script-location", *args], heard, launcher_env())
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
    if deps_current(tree):
        return
    report("Installing launcher dependencies…")
    cut = not DEPS_MARKER.exists()
    before = "" if cut else DEPS_MARKER.read_text(encoding="utf-8")
    DEPS_MARKER.unlink(missing_ok=True)
    try:
        pip_install([*(["--ignore-installed"] if cut else []),
                     "--only-binary=:all:", "-r", tree / "desktop" / "requirements.txt"], report)
    except RuntimeError:
        if not cut and not CHILD.over:      # pip ended by itself: each package is whole, old or new
            flush_tree(RUNTIME_DIR)
            DEPS_MARKER.write_text(before, encoding="utf-8")
        raise
    flush_tree(RUNTIME_DIR)
    DEPS_MARKER.write_text(deps_key(tree), encoding="utf-8")


def launch() -> None:
    """Start the launcher and let this process go. No exec on Windows — the
    shortcut and Explorer never wait on us, so a child is as good as a
    replacement, and it is the one whose name Task Manager shows."""
    log(f"start {LAUNCHER_EXE} -m desktop")
    subprocess.Popen([str(LAUNCHER_EXE), "-m", "desktop"], cwd=str(APP_DIR),
                     env=launcher_env())


# ================================================================
# UI
# ================================================================

import tkinter as tk   # noqa: E402  (kept below the headless helpers on purpose)


def _label(parent, text, *, color=TEXT, size=11, weight="normal", **kw):
    return tk.Label(parent, text=text, bg=kw.pop("bg", BG), fg=color,
                    font=(UI_FONT, size, weight), **kw)


class BootstrapWindow:
    """Same screen as the macOS bundle's, drawn in device pixels: Tk on Windows
    is not DPI-aware unless the process says so, and the alternative is a
    blurred window on every high-density laptop."""

    def __init__(self, one):
        """`one`: this process's hold on the data folder, taken (main)."""
        self.one = one
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except (AttributeError, OSError):
            ctypes.windll.user32.SetProcessDPIAware()
        self.root = tk.Tk()
        self.root.title("Sautium")
        self.root.iconbitmap(default=str(ICON))
        self.root.configure(bg=BG)
        self.scale = self.root.winfo_fpixels("1i") / 96
        self.root.geometry(f"{self.px(560)}x{self.px(420)}")
        self.root.resizable(False, False)
        self.events: queue.Queue = queue.Queue()

        self.body = tk.Frame(self.root, bg=BG)
        self.body.pack(fill="both", expand=True, padx=self.px(32), pady=self.px(28))

        _label(self.body, "Sautium.", color=AMBER, size=24, weight="bold").pack(anchor="w")
        self.subtitle = _label(self.body, "", color=MUTED, size=11)
        self.subtitle.pack(anchor="w", pady=(self.px(2), 0))

        self.content = tk.Frame(self.body, bg=BG)
        self.content.pack(fill="both", expand=True, pady=(self.px(24), 0))

        self.root.after(80, self._drain)

    def px(self, n: int) -> int:
        return round(n * self.scale)

    def _button(self, parent, text, command, *, primary=False):
        bg = AMBER if primary else SURFACE
        fg = BG if primary else TEXT
        frame = tk.Frame(parent, bg=bg, highlightthickness=0 if primary else 1,
                         highlightbackground=DIVIDER)
        label = tk.Label(frame, text=text, bg=bg, fg=fg, font=(UI_FONT, 10),
                         padx=self.px(16), pady=self.px(7), cursor="hand2")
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
        self.status = _label(self.content, "Starting…", size=12)
        self.status.pack(anchor="w")
        self.progress = ProgressBar(self.content, self.px)
        self.progress.pack(anchor="w", pady=(self.px(14), self.px(18)))
        self.progress.start()
        self.detail = tk.Text(self.content, height=9, bg=SURFACE, fg=DIM,
                              font=(MONO_FONT, 9), relief="flat", wrap="none",
                              highlightthickness=0, padx=self.px(12), pady=self.px(10))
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
        self.root.destroy()

    def _on_error(self, message: str):
        # This window only shows a message now: opened again, Sautium starts
        self.one.let_go()
        self.progress.stop()
        self.subtitle.configure(text="Setup failed")
        self._clear()
        _label(self.content, "Something went wrong", color=RED, size=14,
               weight="bold").pack(anchor="w")
        _label(self.content, message, color=MUTED, size=10, wraplength=self.px(480),
               justify="left").pack(anchor="w", pady=(self.px(8), 0))
        _label(self.content, str(LOG_PATH), color=DIM, size=9).pack(anchor="w", pady=(self.px(12), 0))
        row = tk.Frame(self.content, bg=BG)
        row.pack(anchor="w", pady=(self.px(20), 0))
        self._button(row, "Open log", lambda: os.startfile(str(LOG_PATH))).pack(side="left")
        self._button(row, "Quit", self.root.destroy, primary=True).pack(
            side="left", padx=(self.px(10), 0))


class ProgressBar(tk.Canvas):
    """Indeterminate sweep — pip gives no usable percentage and a fake one
    would be a lie."""

    def __init__(self, parent, px):
        self.width, self.height, self.block = px(480), px(4), px(140)
        super().__init__(parent, width=self.width, height=self.height,
                         bg=DIVIDER, highlightthickness=0)
        self._block = self.create_rectangle(0, 0, self.block, self.height,
                                            fill=AMBER, width=0)
        self._x = -self.block
        self._step_px = px(6)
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
        self._x += self._step_px
        if self._x > self.width:
            self._x = -self.block
        self.coords(self._block, self._x, 0, self._x + self.block, self.height)
        self.after(16, self._step)


def start_worker(window: BootstrapWindow) -> None:
    def work():
        try:
            detail = lambda line: window.post("detail", line)
            status = lambda text: window.post("status", text)
            # The payload's packages before its updater runs: it verifies the
            # release. Over a clone that is a reinstall's own step, and a
            # reinstall that cannot run (offline, say) waits for the next
            # start rather than keep a working clone from launching.
            if tree_cut():
                settle_tree(detail, status)
            if tree_is_clone():
                if not clone_reconciled():
                    try:
                        install_deps(detail, PAYLOAD)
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
    if not PAYLOAD.exists() or not RUNTIME_PYTHON.exists():
        sys.exit("bootstrap.py runs from the installed Sautium folder, not on its own")

    claim_app_identity()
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
        launch()
        return

    log(f"--- bootstrap {bundle_build_id()} ---")
    window = BootstrapWindow(one)
    one.watch(lambda: window.post("show"))
    window.show_progress("Setting up — this happens once.")
    start_worker(window)
    window.root.mainloop()
    CHILD.end()


if __name__ == "__main__":
    main()
