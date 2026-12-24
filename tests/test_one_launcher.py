"""One launcher a data folder (desktop/one_launcher.py). Until 2026-12-23 a
second start — another click on the shortcut while the first was in the tray,
a run from a terminal — was a second launcher on one database: each took the
other's backend for an orphan, stopped it, and the first one's watchdog
started its own again. Now the second shows the first one's window and ends,
whatever state the first is in.

Two real processes meet here through the system's own lock and event; the
window is the one thing stood in for. The Windows half (a named event,
msvcrt's lock) ran the same steps on Windows' Python by hand, 2026-12-23."""

import subprocess
import sys
import threading
import types
from pathlib import Path

import pytest

from desktop import one_launcher
from desktop.one_launcher import OneLauncher

REPO = Path(__file__).resolve().parents[1]


def another(folder: Path, code: str) -> str:
    """`code` in another process, `one` its hold on `folder`; what it printed."""
    done = subprocess.run([sys.executable, "-c", _HOLD.format(folder=str(folder)) + code],
                          cwd=REPO, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


_HOLD = ("from pathlib import Path\n"
         "from desktop.one_launcher import OneLauncher\n"
         "one = OneLauncher(Path({folder!r}))\n")
ASK = "print(one.take()); one.show_the_first()"


@pytest.fixture
def one(tmp_path):
    held = OneLauncher(tmp_path)
    yield held
    held.let_go()


def test_the_second_launcher_is_refused_and_the_first_shows_its_window(one, tmp_path):
    assert one.take()
    shown = threading.Event()
    one.watch(shown.set)
    assert another(tmp_path, ASK) == "False"
    assert shown.wait(10)


def test_a_word_said_before_the_first_one_has_a_window_waits_for_it(one, tmp_path):
    """Starting: the folder is held, the window comes seconds later."""
    assert one.take()
    assert another(tmp_path, ASK) == "False"
    shown = threading.Event()
    one.watch(shown.set)
    assert shown.wait(10)


def test_each_start_is_a_word_of_its_own(one, tmp_path):
    one.take()
    shown = threading.Semaphore(0)
    one.watch(shown.release)
    for _ in range(3):
        another(tmp_path, ASK)
        assert shown.acquire(timeout=10)


def test_let_go_hands_the_folder_to_the_successor_and_its_words_too(one, tmp_path):
    """An update's relaunch: the successor asks while this process still
    runs, and a start after that is the successor's to answer."""
    one.take()
    shown = threading.Event()
    one.watch(shown.set)
    one.let_go()
    assert one._listener is None
    successor = OneLauncher(tmp_path)
    assert successor.take()
    assert not one.take()                       # a relaunch that failed after all: somebody has it
    theirs = threading.Event()
    successor.watch(theirs.set)
    another(tmp_path, ASK)
    assert theirs.wait(10) and not shown.is_set()
    successor.let_go()
    assert one.take()


def test_a_launcher_that_was_killed_holds_nothing_and_neither_does_what_it_started(tmp_path):
    first = subprocess.Popen(
        [sys.executable, "-c", _HOLD.format(folder=str(tmp_path)) +
         "import subprocess, sys, time\n"
         "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], close_fds=False)\n"
         "print(one.take(), child.pid, flush=True)\n"
         "after = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], close_fds=False)\n"
         "print(after.pid, flush=True); time.sleep(60)"],
        cwd=REPO, stdout=subprocess.PIPE, text=True)
    held, before = first.stdout.readline().split()
    after = first.stdout.readline().strip()
    one = OneLauncher(tmp_path)
    try:
        assert held == "True" and not one.take()
        first.kill()
        first.wait()
        assert one.take()                       # its children, both alive, do not hold it
    finally:
        one.let_go()
        subprocess.run(["kill", before, after], check=False)


def test_another_accounts_data_folder_is_another_node(one, tmp_path):
    one.take()
    theirs = tmp_path / "another"
    theirs.mkdir()
    assert another(theirs, "print(one.take())") == "True"


def test_a_first_launcher_that_cannot_be_reached_leaves_a_word_not_nothing(tmp_path, capsys):
    OneLauncher(tmp_path).show_the_first()
    assert capsys.readouterr().err.strip() == "Sautium is already running."


# -- the launcher ------------------------------------------------------------------------

@pytest.fixture
def launcher(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    return pytest.importorskip("desktop.launcher")


def test_a_second_launcher_opens_no_log_and_no_window(launcher, tmp_path, monkeypatch):
    first = OneLauncher(tmp_path / "Sautium")
    (tmp_path / "Sautium").mkdir()
    first.take()
    shown = threading.Event()
    first.watch(shown.set)
    monkeypatch.setattr(launcher, "_run", lambda *a: pytest.fail("a second launcher ran"))
    try:
        launcher.main()
        assert shown.wait(10)
        assert not (tmp_path / "Sautium" / "launcher.log").exists()
    finally:
        first.let_go()


def test_a_launcher_that_broke_lets_the_folder_go_for_the_next_start(launcher, tmp_path, monkeypatch):
    def broke(one, data_dir):
        assert not OneLauncher(data_dir).take()
        raise RuntimeError("Tcl wasn't installed properly")
    monkeypatch.setattr(launcher, "_run", broke)
    with pytest.raises(RuntimeError):
        launcher.main()
    after = OneLauncher(tmp_path / "Sautium")
    assert after.take()
    after.let_go()


class Inline(threading.Thread):
    def start(self):
        self.run()


def _relaunching(launcher, one, monkeypatch, **kw):
    calls = []
    app = types.SimpleNamespace(
        _one=one, _shutting_down=False, _quit_asked=False,
        service_manager=types.SimpleNamespace(closing=lambda: None),
        api_client=types.SimpleNamespace(close_streams=lambda: None),
        _cover=lambda words: None, update=lambda: None, ui_call=lambda fn: fn(),
        _stop_everything=lambda: calls.append("stopped"),
        _final_quit=lambda: calls.append("ended"), _stay_after_all=lambda: calls.append("stayed"), **kw)
    monkeypatch.setattr(launcher.threading, "Thread", Inline)
    monkeypatch.delenv("SAUTIUM_BOOTSTRAP", raising=False)
    return app, calls


def test_an_updates_relaunch_lets_go_before_its_successor_starts(launcher, one, tmp_path, monkeypatch):
    one.take()
    app, calls = _relaunching(launcher, one, monkeypatch)

    def start(cmd, **kw):
        successor = OneLauncher(tmp_path)
        calls.append(("successor", successor.take()))
        successor.let_go()
    monkeypatch.setattr(launcher.subprocess, "Popen", start)
    launcher.LauncherApp._restart_self(app)
    assert calls == ["stopped", ("successor", True), "ended"]


@pytest.mark.parametrize("taken", [False, True])
def test_a_relaunch_that_started_nothing_takes_the_folder_back_or_ends(launcher, one, tmp_path, monkeypatch, taken):
    """The successor did not start: this launcher stays the folder's one, or
    — somebody clicked the shortcut meanwhile — leaves it to that one."""
    one.take()
    one.let_go()
    other = OneLauncher(tmp_path)
    if taken:
        other.take()
    calls = []
    app = types.SimpleNamespace(
        _one=one, _quit_asked=False, _watch_other_starts=lambda: calls.append("watching"),
        _final_quit=lambda: calls.append("ended"), ui_call=lambda fn: None, _update_flow_idle=None,
        service_manager=types.SimpleNamespace(reopen=lambda: calls.append("reopened"),
                                              start_all=lambda: calls.append("started")))
    monkeypatch.setattr(launcher.threading, "Thread", Inline)
    launcher.LauncherApp._stay_after_all(app)
    other.let_go()
    assert calls == (["ended"] if taken else ["watching", "reopened", "started"])


@pytest.mark.parametrize("wizard", [False, True])
def test_the_window_that_comes_forward_is_the_set_ups_while_it_runs(launcher, wizard):
    calls = []

    def window(name):
        return types.SimpleNamespace(**{step: (lambda step=step: calls.append((name, step)))
                                        for step in ("deiconify", "lift", "focus_force")})
    app = window("launcher")
    app._wizard = window("set-up") if wizard else None
    launcher.LauncherApp._show_from_tray(app)
    shown = "set-up" if wizard else "launcher"
    assert calls == [(shown, "deiconify"), (shown, "lift"), (shown, "focus_force")]


@pytest.mark.parametrize("said", [None, True])
def test_the_first_time_the_x_hides_the_window_it_says_so_once(launcher, monkeypatch, said):
    from desktop import tray
    made = {}
    monkeypatch.setattr(tray, "create_tray", lambda **kw: made.update(kw) or "icon")
    saved = []
    monkeypatch.setattr(launcher, "save_config", lambda config: saved.append(dict(config)))
    app = types.SimpleNamespace(tray=None, _shutting_down=False, withdraw=lambda: None,
                                config={"tray_word_said": said}, ui_call=lambda fn: fn())
    app._keep_config = lambda: launcher.LauncherApp._keep_config(app)
    app._say_in_tray = lambda icon: launcher.LauncherApp._say_in_tray(app, icon)
    monkeypatch.setattr(launcher.sys, "platform", "win32")
    launcher.LauncherApp._minimize_to_tray(app)
    if said:
        assert made["first_word"] is None
        return
    words = []
    made["first_word"](types.SimpleNamespace(HAS_NOTIFICATION=True, notify=lambda *a: words.append(a)))
    assert words == [launcher.TRAY_WORD] and saved == [app.config] == [{"tray_word_said": True}]
    body, title = launcher.TRAY_WORD
    assert len(body) < 256 and len(title) < 64          # what Windows' notification holds
    app.config = {}
    made["first_word"](types.SimpleNamespace(HAS_NOTIFICATION=False))
    assert app.config == {} and len(saved) == 1          # nothing was said: not remembered as said


# -- the bootstraps -----------------------------------------------------------------------

def test_the_names_the_bootstraps_and_the_launcher_meet_by():
    """A contract between releases: an installed bootstrap keeps its own
    payload's copy of the file for as long as nobody runs a newer installer."""
    assert (one_launcher.LOCK_NAME, one_launcher.FIFO_NAME) == ("launcher.lock", "launcher.show")
