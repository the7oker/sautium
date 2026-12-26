"""`python -m desktop`: the launcher — and what is left of it when it cannot
start. Started from Finder or Explorer it has no console, so an error that
escaped it left no window, no line in launcher.log and nothing for the owner
to send to support. Here the error is logged, and a bare window offers the
report the node-down panel offers (diag_bundle.save_and_show). Plain Tk: what
broke may be the launcher's own widgets."""

import contextlib
import logging
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

logger = logging.getLogger("desktop")


def back_to_one_version() -> None:
    """An update cut while git laid its files leaves modules of two releases,
    which cannot import each other: under an installer's bootstrap from before
    0.3.20, which looks for no cut, each start ended in cannot_start until the
    next installer. git lays this file before the launcher's own, so it uses
    none of them: the files go back to the version HEAD names, what differed is
    kept as a patch (as updater.settle does), and that version's launcher goes
    on from there. git's own lock is the word that a move was cut, and goes
    last: the mending may be cut too."""
    tree = Path(__file__).resolve().parent.parent
    lock = tree / ".git" / "index.lock"
    # Only a tree a bootstrap started: a developer's is his to look at
    if "SAUTIUM_BOOTSTRAP" not in os.environ or not lock.exists():
        return
    import psutil
    for process in psutil.process_iter(["name"]):
        if (process.info["name"] or "").lower().startswith("git"):
            with contextlib.suppress(psutil.Error):         # it ended, or is another account's
                if Path(process.cwd()).is_relative_to(tree):
                    process.wait()                          # it outlived its launcher, and lays files yet

    def git(*args, **env):
        return subprocess.run(["git", *args], cwd=tree, env={**os.environ, **env}, capture_output=True,
                              encoding="utf-8", errors="replace",
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    head = git("rev-parse", "--verify", "--quiet", "HEAD").stdout.strip()
    if not lock.exists() or not head:       # no HEAD: the bundled copy, whole, on its way to a checkout
        return
    kept = tree.parent / "local-edits"
    kept.mkdir(exist_ok=True)
    git("diff", "--binary", f"--output={kept / time.strftime(f'%Y%m%d-%H%M%S-{head[:12]}.patch')}", "HEAD")
    index = tree / ".git" / "index.whole"
    for left in index.parent.glob(index.name + "*"):
        left.unlink()
    put = git("reset", "--hard", "HEAD", GIT_INDEX_FILE=str(index))
    if put.returncode != 0:
        raise RuntimeError(f"an update was cut short, and its files could not be put back: {put.stderr.strip()}")
    # What it had laid that this version has not would run beside it: a
    # migration, say. The newest release fetched is the one it was laying.
    coming = git("for-each-ref", "--count=1", "--sort=-v:refname", "--format=%(refname)", "refs/sautium/releases")
    laid = git("diff", "--name-only", "-z", "--no-renames", "--diff-filter=A", "HEAD", coming.stdout.strip())
    for file in (tree / name for name in laid.stdout.split("\0") if name):
        if file.parent.resolve().is_relative_to(tree):
            file.unlink(missing_ok=True)
    os.replace(index, tree / ".git" / "index")
    lock.unlink()


def cannot_start(error: Exception) -> None:
    # Words written for the person (config_manager.SettingsError) are said as
    # they are; anything else names what broke
    detail = str(error) if getattr(error, "plain_words", False) else f"{type(error).__name__}: {error}"
    data_dir = None
    try:
        from desktop.config_manager import get_data_dir
        data_dir = get_data_dir()
        if not logging.getLogger().handlers:      # it died before main() set up the log
            logging.basicConfig(filename=data_dir / "launcher.log", encoding="utf-8",
                                level=logging.INFO,
                                format="%(asctime)s [%(name)s] %(levelname)s: %(message)s")
        logger.critical("Sautium could not start", exc_info=error)
    except Exception as e:
        # The data folder, or the log in it, is what failed: the window
        # still says why, and that nothing could be written.
        detail += f"\n\nNothing could be written either — {type(e).__name__}: {e}"
    try:
        _offer_report(data_dir, detail)
    except Exception:
        logger.error("Sautium could not show why it did not start", exc_info=True)


def save_report(data_dir: Path, detail: str) -> str:
    """The line the window shows: the report saved and shown, or why not and
    where the log is. The config is not read — it may be what broke."""
    try:
        from desktop import diag_bundle
        return diag_bundle.save_and_show(data_dir=data_dir, config={},
                                         state="Sautium could not start", detail=detail)
    except Exception as e:
        logger.error("Diagnostic report failed", exc_info=True)
        return f"Report not saved: {e}. The log: {data_dir / 'launcher.log'}"


def _report_window(tk):
    """The window the report is offered in. One Tk per process: on Aqua a
    second root ran the idle work of a first one whose window was gone, and
    trapped (Tk 9, SIGTRAP in showRootWindow, 2026-10-07). So when the
    launcher died with its own root built, the report is a window of that
    root — hidden, its timers (the start sequence among them) cancelled."""
    stale = tk._default_root
    if stale is None:
        return tk.Tk()
    stale.tk.eval("foreach id [after info] {after cancel $id}")
    stale.tk.call("wm", "withdraw", ".")
    return tk.Toplevel(stale)


def _offer_report(data_dir: Optional[Path], detail: str) -> None:
    import tkinter as tk
    from tkinter import font as tkfont

    win = _report_window(tk)
    win.title("Sautium")
    win.resizable(False, False)
    win.protocol("WM_DELETE_WINDOW", win.quit)
    heading = tkfont.nametofont("TkDefaultFont", root=win).copy()
    heading.configure(size=15, weight="bold")
    body = tk.Frame(win, padx=24, pady=20)
    body.pack(fill="both")
    tk.Label(body, text="Sautium could not start", font=heading).pack(anchor="w")
    tk.Label(body, text=detail, wraplength=420, justify="left").pack(anchor="w", pady=(6, 0))
    tk.Label(body, wraplength=420, justify="left",
             text=("Save a report (the logs, without passwords or keys) and send it to "
                   "support by email or any messenger." if data_dir is not None else
                   "Send a screenshot of this window to support by email or any "
                   "messenger.")).pack(anchor="w", pady=(14, 12))
    row = tk.Frame(body)
    row.pack(anchor="w")
    note = tk.Label(body, text="", wraplength=420, justify="left")
    if data_dir is not None:
        button = tk.Button(row, text="Save Report for Support")
        button.pack(side="left", padx=(0, 8))
        outcome: queue.Queue = queue.Queue()

        def collect():
            # The launcher's ui_call pump in small: Tk is touched from its own
            # thread only (LauncherApp.ui_call says why), while a report is made.
            try:
                line = outcome.get_nowait()
            except queue.Empty:
                win.after(100, collect)
                return
            note.configure(text=line)
            button.configure(state="normal")

        def save():
            # Off the Tk thread: the system facts probe the tools.
            button.configure(state="disabled")
            note.configure(text="Collecting the report…")
            threading.Thread(target=lambda: outcome.put(save_report(data_dir, detail)),
                             daemon=True).start()
            win.after(100, collect)

        button.configure(command=save)
    # Quit leaves the loop and the process ends with it: tearing a root down
    # before exit is the Aqua path above.
    tk.Button(row, text="Quit", command=win.quit).pack(side="left")
    note.pack(anchor="w", pady=(10, 0))
    win.lift()
    win.focus_force()
    # The loop itself, not a dead launcher's override of it (customtkinter's
    # shows its window).
    tk.Misc.mainloop(win)


if __name__ == "__main__":
    try:
        back_to_one_version()
        from desktop.launcher import main
        main()
    except Exception as error:
        cannot_start(error)
        sys.exit(1)
