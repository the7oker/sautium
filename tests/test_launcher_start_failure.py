"""A launcher that cannot start says so (desktop/__main__.py). Started from
Finder or Explorer it has no console, and an error that escaped it left no
window and no line in launcher.log: support had nothing to read. The error
goes to the log however early it came, and the report the window offers
says where the log is when the report itself cannot be made."""

import ast
import logging
import os
import queue
import re
import subprocess
import sys
import threading
import types

import pytest

from desktop import __main__ as entry
from desktop import diag_bundle
from tests.conftest import REPO_ROOT


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    return tmp_path / "Sautium"


def test_an_error_before_the_log_was_set_up_still_reaches_launcher_log(data_dir, monkeypatch):
    shown = []
    monkeypatch.setattr(entry, "_offer_report", lambda d, detail: shown.append((d, detail)))
    monkeypatch.setattr(logging.root, "handlers", [])     # main() never ran
    level = logging.root.level
    try:
        raise ImportError("No module named 'customtkinter'")
    except ImportError as e:
        error = e
    try:
        entry.cannot_start(error)
    finally:
        for handler in logging.root.handlers:
            handler.close()
        logging.root.setLevel(level)
        encodings = [getattr(h, "encoding", None) for h in logging.root.handlers]
    log = (data_dir / "launcher.log").read_text(encoding="utf-8")
    assert "CRITICAL: Sautium could not start" in log
    assert "Traceback" in log and "No module named 'customtkinter'" in log
    assert shown == [(data_dir, "ImportError: No module named 'customtkinter'")]
    # UTF-8 whatever the locale: a cp1252 log dropped the record of a
    # traceback naming C:\Users\Валерій, and nothing else could say it
    assert encodings == ["utf-8"]


def test_a_launcher_that_cannot_write_anything_still_says_why(monkeypatch):
    from desktop import config_manager
    shown = []
    monkeypatch.setattr(entry, "_offer_report", lambda d, detail: shown.append((d, detail)))

    def refused():
        raise PermissionError(13, "Permission denied")
    monkeypatch.setattr(config_manager, "get_data_dir", refused)
    entry.cannot_start(RuntimeError("Tcl wasn't installed properly"))
    assert shown == [(None, "RuntimeError: Tcl wasn't installed properly\n\nNothing could be "
                            "written either — PermissionError: [Errno 13] Permission denied")]


def test_a_launcher_root_that_exists_is_reused_hidden_and_its_timers_cancelled():
    # One Tk per process: on Aqua a second root after the first one's window
    # went trapped (Tk 9, SIGTRAP in showRootWindow) — the report becomes a
    # window of the root the launcher left, hidden, its start sequence never run
    calls = []
    stale = types.SimpleNamespace(tk=types.SimpleNamespace(
        eval=lambda script: calls.append(("eval", script)),
        call=lambda *args: calls.append(("call",) + args)))
    tk = types.SimpleNamespace(_default_root=stale, Tk=lambda: "a new root",
                               Toplevel=lambda master: ("a window of", master))
    assert entry._report_window(tk) == ("a window of", stale)
    assert calls == [("eval", "foreach id [after info] {after cancel $id}"),
                     ("call", "wm", "withdraw", ".")]
    tk._default_root = None
    assert entry._report_window(tk) == "a new root"


def test_a_session_marker_the_disk_refuses_does_not_stop_the_start(data_dir, monkeypatch):
    launcher = pytest.importorskip("desktop.launcher")
    from desktop.p2p import diag_events

    def full_disk(path):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(diag_events, "write_session_marker", full_disk)
    started = []
    app = types.SimpleNamespace(
        service_manager=types.SimpleNamespace(), _agents_to_pin=lambda progress: None, _say_progress=None,
        _start_services=lambda: started.append(True),
        ui_call=lambda fn: None, _show_pending_changelog=lambda: None,
        _on_backend_event=None, _on_backend_state=None,
        _check_updates_background=lambda: None)

    class Inline(threading.Thread):
        def start(self):
            self.run()
    monkeypatch.setattr(launcher.threading, "Thread", Inline)
    launcher.LauncherApp._startup_sequence(app)
    assert started == [True] and app._session_start == (data_dir, None)


def test_try_again_starts_every_service_from_the_panel(data_dir, monkeypatch):
    """The X hides a node that is down and the shortcut only shows it again:
    the panel has a start of its own, and one that fails is on it again."""
    launcher = pytest.importorskip("desktop.launcher")
    monkeypatch.setattr(launcher.threading, "Thread", type("Inline", (threading.Thread,), {
        "start": lambda self: self.run()}))
    data_dir.mkdir(parents=True)
    said, answers = [], [False, OSError("the disk")]

    def start_all(progress_cb):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer
    app = types.SimpleNamespace(
        service_manager=types.SimpleNamespace(start_all=start_all, last_failure="Port 18000 is used"),
        _progress_text=types.SimpleNamespace(configure=lambda **kw: None), _say_progress=None, _tree_moved=False,
        _mend_tree=lambda: False,
        _set_status=lambda state, words: said.append((state, words)), ui_call=lambda fn: fn(),
        _show_node_down=lambda status, detail: said.append((status, detail)))
    app._start_services = lambda: launcher.LauncherApp._start_services(app)
    button = types.SimpleNamespace(configure=lambda **kw: said.append(kw))
    for _ in range(2):
        launcher.LauncherApp._try_again(app, button)
    starting = [{"state": "disabled"}, ("starting", "Starting services...")]
    # The first one's failure is ServiceManager's own word to the window (on_backend_state)
    assert said == starting + starting + [("Startup failed", "the disk")]


def test_a_download_asked_for_in_the_set_up_is_remembered_until_it_starts(data_dir, monkeypatch):
    """The wish was cleared before the call: a refusal — a full disk — forgot
    it, with a line in the log alone (until 2026-12-23)."""
    launcher = pytest.importorskip("desktop.launcher")
    said, saved = [], []
    monkeypatch.setattr(launcher, "save_config", lambda config: saved.append(
        [config[k]["download_dump"] for k in ("mb_slice", "lb_slice")]))
    answers = {"mb": {"detail": "4 GB free, 30 GB needed"}, "lb": None}
    app = types.SimpleNamespace(
        config={"mb_slice": {"download_dump": True}, "lb_slice": {"download_dump": True}},
        api_client=types.SimpleNamespace(mb_dump_start=lambda: answers["mb"], lb_dump_start=lambda: answers["lb"]),
        _progress_text=types.SimpleNamespace(configure=lambda text: said.append(text)))
    app._keep_config = lambda: launcher.LauncherApp._keep_config(app)
    on_tk, askers = queue.SimpleQueue(), []
    app.ui_call = on_tk.put
    for ask in ("mb_dump_start", "lb_dump_start"):      # the window waits for neither answer
        answer = getattr(app.api_client, ask)
        setattr(app.api_client, ask,
                lambda answer=answer: (askers.append(threading.current_thread()), answer())[1])

    def start(app):
        launcher.LauncherApp._start_wished_downloads(app)
        for thread in [t for t in threading.enumerate() if t.name == "wished-downloads"]:
            thread.join(10)
        while not on_tk.empty():
            on_tk.get()()
    start(app)
    assert askers and threading.current_thread() not in askers
    assert saved == [] and said == [
        "The music catalogue did not start downloading: 4 GB free, 30 GB needed. Sautium asks again at its next start.",
        "The listening statistics did not start downloading: Sautium's node did not answer. "
        "Sautium asks again at its next start."]
    answers.update(mb={"success": True}, lb={"success": True})
    start(app)
    assert saved == [[False, True], [False, False]] and "Downloading the music catalogue" in said[2]
    start(app)
    assert len(said) == 4


def test_an_unfinished_restore_is_offered_once_a_start_until_it_is_answered(data_dir, monkeypatch):
    launcher = pytest.importorskip("desktop.launcher")
    from desktop import restore
    offered, saved = [], []
    monkeypatch.setattr(restore, "RestoreDialog", lambda parent, **kw: offered.append(kw))
    monkeypatch.setattr(launcher, "save_config", lambda config: saved.append(dict(config)))
    app = types.SimpleNamespace(config={"restore_pending": "/b.sbk"}, _restore_offered=False,
                                _restore_from_backup="the restore")
    app._keep_config = lambda: launcher.LauncherApp._keep_config(app)
    app._forget_unfinished_restore = lambda: launcher.LauncherApp._forget_unfinished_restore(app)
    for _ in range(2):              # the services come up again after a scan
        launcher.LauncherApp._offer_unfinished_restore(app)
    assert [(str(kw["unfinished"]), kw["on_ready"]) for kw in offered] == [(str(launcher.Path("/b.sbk")), "the restore")]
    assert saved == []
    offered[0]["on_leave"]()
    assert saved == [{"restore_pending": ""}]
    app._restore_offered = False    # the next start
    launcher.LauncherApp._offer_unfinished_restore(app)
    assert len(offered) == 1


def test_a_persons_quit_says_which_way_it_came(monkeypatch, caplog):
    """B-577: a launcher that quit left no word of who asked it to, and read
    as one that had fallen. The window's button, the tray and macOS' own Quit
    each say themselves, once and before anything stops; a signal says its
    own (utils.watch_signals) and goes to _quit past them. The launcher's own
    methods, cut out of the file: the test image has no customtkinter to
    import it with."""
    source = (REPO_ROOT / "desktop" / "launcher.py").read_text(encoding="utf-8")
    app_class = next(n for n in ast.parse(source).body if isinstance(n, ast.ClassDef) and n.name == "LauncherApp")
    methods = [n for n in app_class.body if isinstance(n, ast.FunctionDef) and n.name in ("_quit_by", "_minimize_to_tray")]
    launcher = {"logger": logging.getLogger("desktop.launcher"), "sys": types.SimpleNamespace(platform="win32")}
    exec(compile(ast.Module(methods, []), "desktop/launcher.py", "exec"), launcher)
    quits = []
    app = types.SimpleNamespace(_quit=lambda: quits.append(len(caplog.records)), ui_call=lambda fn: fn(),
                                withdraw=lambda: None, _shutting_down=False, _quit_asked=False,
                                tray=None, config={"tray_word_said": True})
    app._quit_by = lambda way: launcher["_quit_by"](app, way)
    monkeypatch.setattr("desktop.tray.create_tray", lambda **ways: ways)
    launcher["_minimize_to_tray"](app)
    with caplog.at_level(logging.INFO, logger="desktop.launcher"):
        app.tray["on_quit"]()
        app._quit_asked = True          # what _quit does first: Cmd+Q again is the same quit
        app.tray["on_quit"]()
    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
        ("INFO", "Quit in the tray: the launcher stops its services and ends")]
    assert quits == [1, 1]              # said first, and once

    assert re.findall(r'_quit_by\("([^"]+)"\)', source) == [
        "macOS' Quit (Cmd+Q, the Dock, a log-out)", "Quit in the window", "Quit in the tray"]
    # the one way in that says its own word elsewhere
    assert re.findall(r"^.*self\._quit\b.*$", source, re.M) == [
        "        watch_signals(lambda: self.ui_call(self._quit), self._stop_for_session_end)",
        "        self._quit()"]


def test_the_report_carries_the_error_and_the_log(data_dir, monkeypatch):
    data_dir.mkdir(parents=True)
    (data_dir / "launcher.log").write_text(
        "2026-10-07 CRITICAL: Sautium could not start\nTraceback (most recent call last):\n",
        encoding="utf-8")
    monkeypatch.setattr("desktop.utils.show_in_file_manager", lambda path: None)
    monkeypatch.setattr(diag_bundle, "system_facts", lambda config, probe_backend=True: {})
    line = entry.save_report(data_dir, "ImportError: No module named 'customtkinter'")
    assert line == "Saved and selected in the file manager — attach it to your message"
    report = next((data_dir / "reports").glob("sautium-report-*.txt")).read_text(encoding="utf-8")
    assert "State: Sautium could not start" in report
    assert "Detail: ImportError: No module named 'customtkinter'" in report
    assert "CRITICAL: Sautium could not start" in report.split("== launcher.log ==")[1]


def test_a_report_that_cannot_be_made_says_where_the_log_is(data_dir, monkeypatch):
    def full_disk(**kwargs):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(diag_bundle, "save_and_show", full_disk)
    assert entry.save_report(data_dir, "ImportError: x") == (
        f"Report not saved: [Errno 28] No space left on device. "
        f"The log: {data_dir / 'launcher.log'}")


# ── a tree an update left of two versions ─────────────────────────────────

@pytest.fixture
def half_laid(tmp_path, monkeypatch):
    """`<data>/app` as `git reset --hard` leaves it when it is cut in the
    middle of desktop/: this release's __main__.py and launcher.py, not yet
    the module they came with, git's lock, HEAD at the release before."""
    for key, value in {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t",
                       "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
                       "XDG_DATA_HOME": str(tmp_path), "LOCALAPPDATA": str(tmp_path), "DISPLAY": "",
                       "SAUTIUM_BOOTSTRAP": "an older installer's"}.items():
        monkeypatch.setenv(key, value)
    app = tmp_path / "Sautium" / "app"
    desktop = app / "desktop"
    desktop.mkdir(parents=True)

    def git(*args):
        return subprocess.run(["git", *args], cwd=app, check=True, capture_output=True, text=True).stdout.strip()

    def lay(**files):
        for name, text in files.items():
            (desktop / f"{name}.py").write_text(text)
    git("init", "-q", "-b", "main")
    lay(__init__="", __main__="the old one's\n", launcher="def main():\n    print('the old launcher starts')\n",
        utils="OLD = 1\n")
    git("add", ".")
    git("commit", "-qm", "the release before")
    lay(__main__=(REPO_ROOT / "desktop" / "__main__.py").read_text(),
        launcher="from desktop import proxies\nfrom desktop.utils import OLD\n", proxies="", new_step="")
    (desktop / "lent").mkdir()
    (desktop / "lent" / "keep.txt").write_text("the release's\n")
    git("add", ".")
    git("commit", "-qm", "this release")
    git("update-ref", "refs/sautium/releases/v0.3.22", "HEAD")
    git("update-ref", "refs/sautium/releases/v0.3.9", "HEAD~1")
    git("reset", "-q", "HEAD~1")
    (desktop / "proxies.py").unlink()
    (desktop / "mine.py").write_text("the owner's\n")
    theirs = (desktop / "lent").rename(tmp_path / "theirs")
    (desktop / "lent").symlink_to(theirs)
    (app / ".git" / "index.lock").write_text("")

    def start():
        ran = subprocess.run([sys.executable, "-m", "desktop"], cwd=app, capture_output=True, text=True, timeout=60)
        return ran.stdout.strip()
    return types.SimpleNamespace(app=app, git=git, start=start, lock=app / ".git" / "index.lock",
                                 kept=app.parent / "local-edits", theirs=theirs / "keep.txt",
                                 mixed=lambda: "proxies" in (desktop / "launcher.py").read_text())


@pytest.mark.parametrize("also", ["", "the index damaged", "this mending cut too"])
def test_a_half_laid_tree_starts_as_the_version_it_was(half_laid, also):
    """Its bootstrap is the installer's, and one from before 0.3.20 looks for
    no cut: every start said "Sautium could not start" until a reinstall."""
    git_dir = half_laid.app / ".git"
    if also == "the index damaged":
        (git_dir / "index").write_bytes(bytes((git_dir / "index").stat().st_size))
    elif also:
        for name in ("index.whole", "index.whole.lock"):
            (git_dir / name).write_text("half")
    assert half_laid.start() == "the old launcher starts"
    assert half_laid.git("status", "--porcelain", "--untracked-files=no") == "" and not half_laid.lock.exists()
    assert not list(git_dir.glob("index.*"))
    assert half_laid.git("ls-files", "--others", "--", "desktop/*.py") == "desktop/mine.py"
    assert half_laid.theirs.exists()                # a link's: not laid here
    if also != "the index damaged":
        [patch] = half_laid.kept.iterdir()
        assert "+from desktop import proxies" in patch.read_text()


def test_a_half_laid_tree_that_cannot_be_put_back_is_tried_again(half_laid, monkeypatch):
    objects = half_laid.app / ".git" / "objects"
    objects.rename(objects.with_name("away"))
    objects.mkdir()
    assert half_laid.start() == "" and half_laid.lock.exists()
    monkeypatch.setattr(entry, "__file__", str(half_laid.app / "desktop" / "__main__.py"))
    with pytest.raises(RuntimeError, match="its files could not be put back: fatal"):
        entry.back_to_one_version()
    objects.rmdir()
    objects.with_name("away").rename(objects)
    assert half_laid.start() == "the old launcher starts"


def test_a_git_still_laying_the_files_is_waited_for(half_laid):
    at_work = subprocess.Popen(["git", "cat-file", "--batch"], cwd=half_laid.app, stdin=subprocess.PIPE)
    found = []
    start = threading.Thread(target=lambda: found.append(half_laid.start()))
    start.start()
    start.join(2)
    assert start.is_alive() and half_laid.mixed()
    at_work.stdin.close()
    at_work.wait(10)
    start.join(30)
    assert found == ["the old launcher starts"]


@pytest.mark.parametrize("whose", ["a developer's", "a copy's on its way to a checkout"])
def test_a_lock_in_another_tree_is_not_this_ones_to_mend(half_laid, monkeypatch, whose):
    if whose == "a developer's":
        monkeypatch.delenv("SAUTIUM_BOOTSTRAP")
    else:
        (half_laid.app / ".git" / "refs" / "heads" / "main").unlink()
    half_laid.start()
    assert half_laid.mixed() and half_laid.lock.exists() and not half_laid.kept.exists()
