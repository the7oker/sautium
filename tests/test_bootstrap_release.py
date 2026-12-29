"""The bootstraps' first checkout is a signed release (desktop/windows/
bootstrap.py, desktop/macos/bootstrap.py): the payload's own updater, run on
the runtime, checks out the newest release that verifies against the
payload's own desktop/release_signers; none → the bundled copy, as with no
network. The payload's packages go in before that checkout, since the
signature check needs them. Each bootstrap loaded as the file it is, on this
interpreter, against a bare origin with throwaway keys."""

import contextlib
import importlib.util
import os
import shutil
import subprocess
import sys
import threading
import types
from pathlib import Path

import psutil
import pytest

from tests.power_cut import Disk, PowerCut
from tests.release_signing import Key, push_signed_tag

DESKTOP = Path(__file__).resolve().parent.parent / "desktop"


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def origin(tmp_path, monkeypatch):
    # Not from the repository's root, whose own desktop/ would hide a
    # bootstrap that forgot to run the payload's code from the payload.
    monkeypatch.chdir(tmp_path)
    for key, value in {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
                       "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}.items():
        monkeypatch.setenv(key, value)
    bare = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    git(bare, "config", "uploadpack.allowFilter", "true")
    seed = tmp_path / "seed"
    git(tmp_path, "clone", "-q", str(bare), str(seed))
    (seed / "desktop").mkdir()
    (seed / "desktop" / "requirements.txt").write_text("released\n")
    _locks(seed)
    (seed / "desktop" / "build_common.py").write_text('VERSION = "0.2.0"\n')
    git(seed, "add", ".")
    git(seed, "commit", "-qm", "release")
    git(seed, "push", "-q", "origin", "HEAD:main")
    return types.SimpleNamespace(url=str(bare), seed=seed, key=Key(sk=True),
                                 tip=git(seed, "rev-parse", "HEAD"))


def _locks(tree: Path) -> None:
    """A release tree's macOS locks (desktop/locks.py), whose core a Mac's
    launcher packages are pinned to (bootstrap.install_deps)."""
    (tree / "backend" / "locks").mkdir(parents=True, exist_ok=True)
    for arch in ("arm64", "x86_64"):
        (tree / "backend" / "locks" / f"macos-{arch}.json").write_text('{"packages": []}\n')


def publish(origin, name, key=None, lightweight=False):
    if lightweight:
        git(origin.seed, "tag", name)
    else:
        push_signed_tag(origin.seed, key or origin.key, origin.tip, name)
    git(origin.seed, "push", "-q", "origin", f"refs/tags/{name}")


def payload(tmp_path, key) -> Path:
    """What an installer carries of the tree: the updater and its verifier,
    and the list of release keys."""
    root = tmp_path / "payload"
    (root / "desktop").mkdir(parents=True)
    (root / "desktop" / "p2p").mkdir()
    for name in ("__init__.py", "config_manager.py", "one_launcher.py", "p2p/__init__.py", "p2p/addrs.py",
                 "proxies.py", "updater.py", "utils.py", "release_verify.py", "requirements.txt"):
        shutil.copy2(DESKTOP / name, root / "desktop" / name)
    _locks(root)
    (root / "desktop" / "release_signers").write_text(key.line() + "\n")
    installer(root, "0.2.0")
    return root


def installer(root: Path, version: str) -> None:
    """Make the payload another installer's: its stated version and its build id."""
    (root / "desktop" / "build_common.py").write_text(
        f'VERSION = "{version}"\nPAYLOAD_ROOTS = ("backend", "desktop", "mcp")\n')
    (root / ".sautium_build").write_text(f"{version}+bundle\n")


def load(path: Path, name: str, monkeypatch):
    if importlib.util.find_spec("tkinter") is None:
        monkeypatch.setitem(sys.modules, "tkinter", types.SimpleNamespace(Canvas=object))
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def windows(tmp_path, monkeypatch, origin):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0, raising=False)
    boot = load(DESKTOP / "windows" / "bootstrap.py", "windows_bootstrap", monkeypatch)
    root = payload(tmp_path, origin.key)
    monkeypatch.setattr(boot, "REPO_URL", origin.url)
    monkeypatch.setattr(boot, "PAYLOAD", root)
    monkeypatch.setattr(boot, "PAYLOAD_SIGNERS", root / "desktop" / "release_signers")
    monkeypatch.setattr(boot, "RUNTIME_PYTHON", Path(sys.executable))
    monkeypatch.setattr(boot, "GIT", shutil.which("git"))
    if sys.version_info < (3, 12):      # the installer's runtime is 3.12 (rmtree's onexc)
        monkeypatch.setattr(boot, "remove_tree", lambda path: shutil.rmtree(path, ignore_errors=True))
    return boot


@pytest.fixture
def macos(tmp_path, monkeypatch, origin):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "share"))
    boot = load(DESKTOP / "macos" / "bootstrap.py", "macos_bootstrap", monkeypatch)
    root = payload(tmp_path, origin.key)
    monkeypatch.setattr(boot, "REPO_URL", origin.url)
    monkeypatch.setattr(boot, "PAYLOAD", root)
    monkeypatch.setattr(boot, "PAYLOAD_SIGNERS", root / "desktop" / "release_signers")
    monkeypatch.setattr(boot, "RUNTIME_PYTHON", Path(sys.executable))
    monkeypatch.setattr(boot, "GIT", Path(shutil.which("git")))
    return boot


@pytest.fixture(params=["windows", "macos"])
def bootstrap(request):
    return request.getfixturevalue(request.param)


def test_the_first_checkout_is_the_newest_verified_release(bootstrap, origin):
    publish(origin, "v0.2.0")
    publish(origin, "v0.3.0", key=Key())                    # a key the payload does not list
    (bootstrap.APP_DIR / ".sautium_build").parent.mkdir(parents=True, exist_ok=True)
    assert bootstrap.clone_tree(lambda _: None) is True
    assert git(bootstrap.APP_DIR, "rev-parse", "HEAD") == origin.tip
    assert (bootstrap.APP_DIR / "desktop" / "requirements.txt").read_text() == "released\n"


def test_the_first_checkout_walks_the_chain_past_a_stolen_key(bootstrap, origin):
    """The daily key A is stolen and rotated out by v0.3.0, which the
    recovery key R signs: a thief's higher tag signed by A is never the first
    checkout of an installer whose list still holds A."""
    a, r, b = origin.key, Key(), Key()
    bootstrap.PAYLOAD_SIGNERS.write_text(a.line("release") + "\n" + r.line("recovery") + "\n")

    def release(name, signers, key):
        (origin.seed / "desktop" / "release_signers").write_text(
            "".join(k.line(f"k{i}") + "\n" for i, k in enumerate(signers)))
        (origin.seed / "desktop" / "build_common.py").write_text(f'VERSION = "{name[1:]}"\n')
        git(origin.seed, "add", ".")
        git(origin.seed, "commit", "-qm", name)
        origin.tip = git(origin.seed, "rev-parse", "HEAD")
        publish(origin, name, key=key)
        return origin.tip

    release("v0.2.0", [a, r], a)                               # the installer's own release
    rotation = release("v0.3.0", [b, r], r)
    release("v0.4.0", [b, r], a)                               # the thief's, on top
    bootstrap.APP_DIR.parent.mkdir(parents=True, exist_ok=True)
    assert bootstrap.clone_tree(lambda _: None) is True
    assert git(bootstrap.APP_DIR, "rev-parse", "HEAD") == rotation


def test_the_payloads_code_runs_without_writing_into_the_payload(bootstrap, origin, monkeypatch):
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    publish(origin, "v0.2.0")
    assert bootstrap.clone_tree(lambda _: None) is True
    assert list(bootstrap.PAYLOAD.rglob("__pycache__")) == []


def _clone_at(bootstrap, origin, name):
    publish(origin, name)
    bootstrap.APP_DIR.parent.mkdir(parents=True, exist_ok=True)
    assert bootstrap.clone_tree(lambda _: None) is True
    bootstrap.PAYLOAD_SEEN.write_text(bootstrap.bundle_build_id())


def _new_release(origin, name, orphan=False):
    if orphan:
        git(origin.seed, "checkout", "-q", "--orphan", "rewritten")
    (origin.seed / "desktop" / "requirements.txt").write_text(f"{name}\n")
    (origin.seed / "desktop" / "build_common.py").write_text(f'VERSION = "{name[1:]}"\n')
    git(origin.seed, "add", ".")
    git(origin.seed, "commit", "-qm", name)
    origin.tip = git(origin.seed, "rev-parse", "HEAD")
    publish(origin, name)


def test_a_reinstall_over_a_clone_moves_it_past_a_rewritten_history(bootstrap, origin):
    _clone_at(bootstrap, origin, "v0.2.0")
    _new_release(origin, "v0.3.0", orphan=True)
    installer(bootstrap.PAYLOAD, "0.3.0")                      # the next installer
    bootstrap.sync_payload(lambda _: None)
    assert git(bootstrap.APP_DIR, "rev-parse", "HEAD") == origin.tip
    assert bootstrap.PAYLOAD_SEEN.read_text().strip() == "0.3.0+bundle"


def test_the_bundle_that_reconciled_a_clone_never_runs_over_it_again(bootstrap, origin, monkeypatch):
    """Round 2's A: the worker also runs over a clone for a stale package
    marker or a relaunch after an update — the same bundle must not move it."""
    _clone_at(bootstrap, origin, "v0.2.0")
    _new_release(origin, "v0.3.0", orphan=True)
    ran = []
    monkeypatch.setattr(bootstrap, "install_release", lambda report: ran.append(1))
    bootstrap.sync_payload(lambda _: None)
    assert ran == []


def test_an_older_installer_never_moves_a_clone(bootstrap, origin):
    _clone_at(bootstrap, origin, "v0.2.0")
    _new_release(origin, "v0.3.0")
    git(bootstrap.APP_DIR, "fetch", "-q", "origin", "refs/tags/v0.3.0")
    git(bootstrap.APP_DIR, "checkout", "-q", "--force", "-B", "main", "FETCH_HEAD")   # its updater took v0.3.0
    held = git(bootstrap.APP_DIR, "rev-parse", "HEAD")
    _new_release(origin, "v0.4.0", orphan=True)                               # a rewrite above it
    installer(bootstrap.PAYLOAD, "0.2.5")                                      # an older installer run again
    bootstrap.sync_payload(lambda _: None)
    assert git(bootstrap.APP_DIR, "rev-parse", "HEAD") == held
    assert bootstrap.PAYLOAD_SEEN.read_text().strip() == "0.2.5+bundle"


def test_a_reinstall_that_cannot_reach_origin_is_tried_again(bootstrap, origin, tmp_path):
    """Round 3's M1: origin unreachable is no "nothing newer" — the same
    installer looks again at the next start, and then moves the clone."""
    _clone_at(bootstrap, origin, "v0.2.0")
    _new_release(origin, "v0.3.0", orphan=True)
    installer(bootstrap.PAYLOAD, "0.3.0")
    url = git(bootstrap.APP_DIR, "remote", "get-url", "origin")
    git(bootstrap.APP_DIR, "remote", "set-url", "origin", str(tmp_path / "unreachable.git"))
    bootstrap.sync_payload(lambda _: None)
    assert bootstrap.PAYLOAD_SEEN.read_text().strip() == "0.2.0+bundle"
    git(bootstrap.APP_DIR, "remote", "set-url", "origin", url)
    bootstrap.sync_payload(lambda _: None)
    assert git(bootstrap.APP_DIR, "rev-parse", "HEAD") == origin.tip
    assert bootstrap.PAYLOAD_SEEN.read_text().strip() == "0.3.0+bundle"


def test_a_failed_reinstall_is_tried_again(bootstrap, origin, monkeypatch):
    _clone_at(bootstrap, origin, "v0.2.0")
    installer(bootstrap.PAYLOAD, "0.3.0")
    def failing(report):
        raise RuntimeError("python failed (exit 1)")
    monkeypatch.setattr(bootstrap, "install_release", failing)
    bootstrap.sync_payload(lambda _: None)
    assert bootstrap.PAYLOAD_SEEN.read_text().strip() == "0.2.0+bundle"


def test_a_fresh_clone_records_its_bundle(bootstrap, origin):
    publish(origin, "v0.2.0")
    bootstrap.sync_payload(lambda _: None)
    assert bootstrap.tree_is_clone()
    assert bootstrap.PAYLOAD_SEEN.read_text().strip() == "0.2.0+bundle"


def _set_up(bootstrap, monkeypatch) -> bool:
    """Whether the bootstrap would launch at once, its runtime and packages
    taken as in place."""
    if hasattr(bootstrap, "runtime_current"):
        monkeypatch.setattr(bootstrap, "runtime_current", lambda: True)
        bootstrap.DEPS_MARKER.write_text(bootstrap.requirements_hash())
        return bootstrap.is_installed()
    return bootstrap.tree_current()


def test_a_clone_is_set_up_for_the_bundle_that_reconciled_it(bootstrap, origin, monkeypatch):
    _clone_at(bootstrap, origin, "v0.2.0")
    assert _set_up(bootstrap, monkeypatch)
    installer(bootstrap.PAYLOAD, "0.3.0")
    assert not _set_up(bootstrap, monkeypatch)


def test_a_reinstall_that_finds_nothing_newer_keeps_the_clone(bootstrap, origin):
    _clone_at(bootstrap, origin, "v0.2.0")
    held = git(bootstrap.APP_DIR, "rev-parse", "HEAD")
    (bootstrap.APP_DIR / "pgsql").mkdir()
    installer(bootstrap.PAYLOAD, "0.3.0")
    git(origin.seed, "push", "-q", "origin", ":refs/tags/v0.2.0")
    bootstrap.sync_payload(lambda _: None)
    assert git(bootstrap.APP_DIR, "rev-parse", "HEAD") == held
    assert (bootstrap.APP_DIR / "pgsql").is_dir()
    assert bootstrap.PAYLOAD_SEEN.read_text().strip() == "0.3.0+bundle"


def test_an_interrupted_first_checkout_is_no_clone(bootstrap):
    (bootstrap.APP_DIR / ".git").mkdir(parents=True)
    assert not bootstrap.tree_is_clone()


def test_no_signed_release_falls_back_to_the_bundled_copy(bootstrap, origin):
    publish(origin, "v0.2.0", lightweight=True)
    assert bootstrap.clone_tree(lambda _: None) is False
    assert not (bootstrap.APP_DIR / ".git").exists()


def test_a_set_up_leaves_the_launchers_downloads_beside_the_tree(bootstrap, origin):
    """A Mac's threw them away with the tree, a try that failed as well
    (until 2026-12-26)."""
    for beside in ("pgsql", "node"):
        (bootstrap.APP_DIR / beside).mkdir(parents=True)
    old = bootstrap.APP_DIR / "backend" / "old.py"
    old.parent.mkdir()
    old.write_text("the copy's before this one\n")
    (bootstrap.APP_DIR / ".sautium_build").write_text("0.1.1+bundle\n")

    def beside():
        return (bootstrap.APP_DIR / "pgsql").is_dir() and (bootstrap.APP_DIR / "node").is_dir()
    bootstrap.sync_payload(lambda _: None)          # nothing signed yet: the copy
    assert beside() and bootstrap.installed_build_id() == bootstrap.bundle_build_id()
    assert not old.exists() and not (bootstrap.APP_DIR / ".git").exists()
    publish(origin, "v0.2.0")
    bootstrap.sync_payload(lambda _: None)
    assert beside() and bootstrap.tree_is_clone() and bootstrap.clone_reconciled()
    assert not (bootstrap.APP_DIR / ".sautium_build").exists()


@pytest.mark.parametrize("cut", [False, True])
def test_what_the_release_has_no_more_of_the_copy_goes(bootstrap, origin, monkeypatch, cut):
    """The copy an older installer laid under the first checkout. Its files
    stayed beside the release's, on a Mac since 2026-12-26: a migration taken
    back would have been run on the person's database."""
    (origin.seed / ".gitignore").write_text("__pycache__/\nbackend/data/\n")
    _new_release(origin, "v0.2.0")
    app = bootstrap.APP_DIR
    gone = ["backend/old/part.py", "desktop/migrations/150_taken_back.sql"]
    kept = ["backend/data/node.key", "backend/old/__pycache__/part.pyc", "pgsql/bin/pg_ctl", "notes.txt"]

    def lay():
        for name in gone + kept:
            (app / name).parent.mkdir(parents=True, exist_ok=True)
            (app / name).write_text("the copy's, or the node's\n")
    lay()
    assert bootstrap.clone_tree(lambda _: None) is True
    if cut:                                             # before the mark was struck off: the next start's
        lay()
        (app / ".git" / "sautium-move").write_text(
            f'{{"from": null, "to": "{origin.tip}", "name": "v0.2.0", "edits": false}}')
        monkeypatch.setattr(bootstrap, "install_deps", lambda report, tree: None)
        bootstrap.settle_tree(lambda _: None, lambda _: None)
    assert not bootstrap.tree_cut() and git(app, "rev-parse", "HEAD") == origin.tip
    assert [name for name in gone + kept if (app / name).exists()] == kept
    assert "\n".join(["2 file(s) of the copy that this release does not have are removed:", *gone]) \
        in bootstrap.LOG_PATH.read_text()


def test_a_copy_the_launcher_made_a_checkout_starts_again_with_no_network(bootstrap, origin, monkeypatch):
    """No bundle has looked at it yet, so the next start runs the set-up once
    more: it needs no origin, and leaves the tree as it is."""
    from desktop import config_manager, updater, utils
    (origin.seed / "desktop" / "release_signers").write_text(origin.key.line() + "\n")
    _new_release(origin, "v0.2.0")
    with monkeypatch.context() as offline:
        offline.setattr(bootstrap, "install_release", lambda report: False)
        bootstrap.sync_payload(lambda _: None)
    monkeypatch.setattr(utils, "get_project_root", lambda: bootstrap.APP_DIR)
    monkeypatch.setattr(config_manager, "get_data_dir", lambda: bootstrap.ROOT)
    monkeypatch.setattr(updater, "REPOSITORY", origin.url)
    assert updater.check_for_updates().installed.name == "v0.2.0"
    assert bootstrap.tree_is_clone() and not bootstrap.clone_reconciled()
    git(bootstrap.APP_DIR, "remote", "set-url", "origin", "/nowhere.git")
    bootstrap.sync_payload(lambda _: None)
    assert bootstrap.clone_reconciled() and git(bootstrap.APP_DIR, "rev-parse", "HEAD") == origin.tip


class _Window:
    def __init__(self):
        self.posts = []

    def post(self, kind, payload=None):
        self.posts.append(kind)


def _run_worker(boot, monkeypatch, calls, keep_deps=False):
    if not keep_deps:
        monkeypatch.setattr(boot, "install_deps", lambda report, tree=boot.APP_DIR: calls.append(("deps", tree)))
    monkeypatch.setattr(boot, "sync_payload", lambda report: calls.append(("sync", None)))
    monkeypatch.setattr(boot, "reconcile_clone", lambda report: calls.append(("reconcile", None)))
    monkeypatch.setattr(boot, "install_runtime", lambda report: calls.append(("runtime", None)), raising=False)
    threads = []
    real = threading.Thread
    monkeypatch.setattr(boot.threading, "Thread", lambda **kw: threads.append(real(**kw)) or threads[-1])
    window = _Window()
    boot.start_worker(window)
    threads[0].join(10)
    return window


def test_the_payloads_packages_go_in_before_the_first_checkout(bootstrap, monkeypatch):
    calls = []
    window = _run_worker(bootstrap, monkeypatch, calls)
    steps = [step for step in calls if step[0] != "runtime"]
    assert steps == [("deps", bootstrap.PAYLOAD), ("sync", None), ("deps", bootstrap.APP_DIR)]
    assert window.posts[-1] == "done"


def test_a_set_up_with_no_network_says_so(bootstrap, monkeypatch):
    """pip ends by "No matching distribution found", and that was the last the
    window said (until 2026-12-23). The real pip, on an index nobody answers."""
    pytest.importorskip("pip")
    monkeypatch.setattr(bootstrap, "RUNTIME_PYTHON", Path(sys.executable))
    # What a developer set for their own pip is not ours: this one alone ended
    # the first start on "Could not find an activated virtualenv"
    monkeypatch.setenv("PIP_REQUIRE_VIRTUALENV", "1")
    heard = []
    with pytest.raises(RuntimeError) as failed:
        bootstrap.pip_install(["--index-url", "http://127.0.0.1:9/simple", "--retries", "1",
                               "sautium-no-such-package"], heard.append)
    assert str(failed.value) == ("Sautium could not download what it runs on. Check the internet connection, then "
                                 "start Sautium again.")
    assert any("No matching distribution found" in line for line in heard)
    # Anything else that stops pip is no trouble with the network
    with pytest.raises(RuntimeError, match="failed \\(exit"):
        bootstrap.pip_install(["-r", "/no/such/requirements.txt"], heard.append)


def test_what_the_set_up_prints_of_a_name_in_another_alphabet_is_read(bootstrap):
    """A Python writes into a pipe in the machine's code page, and the window
    read "C:\\Users\\\ufffd\ufffd\ufffd" (v0.3.23, a home folder in Cyrillic)."""
    if "windows" not in bootstrap.__name__:
        pytest.skip("a Mac's Python prints UTF-8")
    page = {**os.environ, "LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0", "PYTHONIOENCODING": "cp1251"}
    heard = []
    bootstrap.run_streamed([sys.executable, "-c", r"print('in C:/Users/\u041e\u043b\u044c\u0433\u0430')"], heard.append, page)
    assert heard == ["in C:/Users/Ольга"]


def test_the_set_up_gives_no_advice_about_the_path(bootstrap, monkeypatch):
    ran = []
    monkeypatch.setattr(bootstrap, "run_streamed", lambda cmd, *rest, **how: ran.append(cmd) or 0)
    bootstrap.pip_install(["x"], lambda line: None)
    assert "--no-warn-script-location" in ran[0]


def test_a_full_disk_after_one_lost_try_is_not_said_to_be_the_network(bootstrap, tmp_path, monkeypatch):
    pip = tmp_path / "pip.sh"
    pip.write_text("#!/bin/sh\n"
                   "echo \"WARNING: Retrying (Retry(total=4)) after connection broken by 'ReadTimeoutError'\"\n"
                   "echo 'ERROR: Could not install packages due to an OSError: [Errno 28] No space left on device'\n"
                   "exit 1\n")
    pip.chmod(0o755)
    monkeypatch.setattr(bootstrap, "RUNTIME_PYTHON", pip)
    with pytest.raises(RuntimeError, match="failed \\(exit 1"):
        bootstrap.pip_install(["x"], lambda line: None)


def _a_clone(bootstrap):
    (bootstrap.APP_DIR / ".git" / "refs" / "heads").mkdir(parents=True)
    (bootstrap.APP_DIR / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (bootstrap.APP_DIR / ".git" / "refs" / "heads" / "main").write_text("a" * 40 + "\n")
    (bootstrap.APP_DIR / "desktop").mkdir()
    (bootstrap.APP_DIR / "desktop" / "requirements.txt").write_text("x\n")
    _locks(bootstrap.APP_DIR)


def test_a_reinstall_over_a_clone_has_the_payloads_packages_first_too(bootstrap, monkeypatch):
    _a_clone(bootstrap)
    calls = []
    _run_worker(bootstrap, monkeypatch, calls)
    assert [step for step in calls if step[0] != "runtime"] == \
        [("deps", bootstrap.PAYLOAD), ("reconcile", None), ("deps", bootstrap.APP_DIR)]


def test_a_reconciled_clone_never_gets_the_payloads_packages(bootstrap, monkeypatch):
    _a_clone(bootstrap)
    bootstrap.PAYLOAD_SEEN.write_text(bootstrap.bundle_build_id())
    calls = []
    _run_worker(bootstrap, monkeypatch, calls)
    assert [step for step in calls if step[0] != "runtime"] == [("deps", bootstrap.APP_DIR)]


def test_a_reinstall_that_cannot_run_lets_the_clone_launch(bootstrap, monkeypatch):
    """Offline: the payload's packages cannot be installed. The clone still
    launches, and the reinstall waits for the next start."""
    _a_clone(bootstrap)
    calls = []
    def deps(report, tree=bootstrap.APP_DIR):
        if tree == bootstrap.PAYLOAD:
            raise RuntimeError("python failed (exit 1)")
        calls.append(("deps", tree))
    monkeypatch.setattr(bootstrap, "install_deps", deps)
    window = _run_worker(bootstrap, monkeypatch, calls, keep_deps=True)
    assert window.posts[-1] == "done"
    assert not bootstrap.PAYLOAD_SEEN.exists()


def test_the_macos_runtime_is_in_place_before_the_payloads_packages(macos, monkeypatch):
    calls = []
    _run_worker(macos, monkeypatch, calls)
    assert [step[0] for step in calls] == ["runtime", "deps", "sync", "deps"]


# -- a Mac's own git (desktop/macos_tools) -----------------------------------------------

def test_a_macs_first_clone_fetches_our_git_with_the_payloads_code_first(macos, monkeypatch, tmp_path):
    """No Homebrew, no command line tools: the payload's macos_tools on the
    installed runtime puts git in the data root before the clone runs it."""
    monkeypatch.setattr(macos, "GIT", tmp_path / "share" / "Sautium" / "tools" / "git" / "bin" / "git")
    ran = []
    monkeypatch.setattr(macos, "run_streamed", lambda cmd, report, cwd=None, ok=(0,): ran.append((cmd, cwd)) or 0)
    macos.install_tools(lambda _: None)
    assert ran == [([macos.RUNTIME_PYTHON, "-B", "-m", "desktop.macos_tools", macos.ROOT], macos.PAYLOAD)]
    macos.GIT.parent.mkdir(parents=True)
    macos.GIT.write_text("")
    macos.install_tools(lambda _: None)
    assert len(ran) == 1                                  # there: the launcher keeps it current


def test_a_mac_whose_git_cannot_be_fetched_runs_the_bundled_copy(macos, monkeypatch, tmp_path):
    monkeypatch.setattr(macos, "GIT", tmp_path / "no-such-git")
    def offline(cmd, report, cwd=None, ok=(0,)):
        raise RuntimeError("python3 failed (exit 1)")
    monkeypatch.setattr(macos, "run_streamed", offline)
    assert macos.clone_tree(lambda _: None) is False
    assert "no git (python3 failed (exit 1)) — falling back to the bundled copy" in macos.LOG_PATH.read_text()


def test_a_reinstall_over_a_macs_clone_brings_our_git_before_the_payloads_updater_runs(macos, monkeypatch):
    _a_clone(macos)
    calls = []
    monkeypatch.setattr(macos, "install_tools", lambda report: calls.append(("tools", None)))
    _run_worker(macos, monkeypatch, calls)
    assert calls == [("runtime", None), ("deps", macos.PAYLOAD), ("tools", None), ("reconcile", None),
                     ("deps", macos.APP_DIR)]


def test_every_git_a_mac_runs_is_ours(macos, monkeypatch):
    monkeypatch.setattr(macos, "GIT", macos.TOOLS / "git" / "bin" / "git")
    ours = [str(macos.TOOLS / "git" / "bin"), str(macos.TOOLS / "bin")]
    monkeypatch.setenv("PATH", f"/usr/bin:{ours[1]}:/bin")
    macos.tools_first_on_path()
    import os
    assert os.environ["PATH"].split(os.pathsep) == ours + ["/usr/bin", "/bin"]


def test_a_macs_updater_runs_sautiums_git_and_never_paths(tmp_path, monkeypatch):
    """A Mac without Apple's command line tools has only /usr/bin/git, a stub
    that opens their installer: with Sautium's own git missing, the updater
    says so instead of running PATH's."""
    from desktop import config_manager, updater
    monkeypatch.setattr(updater.sys, "platform", "darwin")
    monkeypatch.setattr(config_manager, "get_data_dir", lambda: tmp_path)
    with pytest.raises(updater.UpdateError, match="not installed yet"):
        updater._git_cmd(["--version"], cwd=str(tmp_path))
    ours = tmp_path / "tools" / "git" / "bin" / "git"
    ours.parent.mkdir(parents=True)
    ours.write_text("#!/bin/sh\necho ours \"$@\"\n")
    ours.chmod(0o755)
    assert updater._git_cmd(["--version"], cwd=str(tmp_path)).stdout == "ours --version\n"
    assert updater._git_bytes(["--version"], cwd=str(tmp_path)).stdout == b"ours --version\n"


# -- one launcher a data folder (desktop/one_launcher) -----------------------------------

@pytest.fixture
def boot_main(bootstrap, tmp_path, monkeypatch):
    """main() up to its window: what it does, in order; `taken` as another
    launcher finds the folder at that moment."""
    from desktop.one_launcher import OneLauncher
    calls = []
    monkeypatch.setattr(bootstrap, "RUNTIME_PYTHON", Path(sys.executable))
    monkeypatch.setattr(bootstrap, "BUNDLED_RUNTIME", tmp_path, raising=False)
    monkeypatch.setattr(bootstrap, "claim_app_identity", lambda: None, raising=False)
    monkeypatch.setattr(bootstrap, "start_worker", lambda window: calls.append("worker"))

    def free():
        other = OneLauncher(bootstrap.ROOT)
        taken = other.take()
        other.let_go()
        return taken
    monkeypatch.setattr(bootstrap, "launch", lambda: calls.append(("launch", free())))

    class Window:
        def __init__(self, one):
            self.one, self.posts, self.shown = one, [], threading.Event()
            self.subtitle = types.SimpleNamespace(configure=lambda **kw: None)
            self.root = types.SimpleNamespace(mainloop=self.loop, destroy=lambda: None)

        def show_progress(self, words):
            calls.append("window")

        def post(self, kind, payload=None):
            self.posts.append(kind)
            self.shown.set()

        def loop(self):
            second = OneLauncher(bootstrap.ROOT)
            calls.append(("a second start", second.take()))
            second.show_the_first()
            assert self.shown.wait(10)
            calls.append(tuple(self.posts))
            real._on_done(self, None)
    real = bootstrap.BootstrapWindow
    monkeypatch.setattr(bootstrap, "BootstrapWindow", Window)
    return calls


def test_a_set_up_under_way_is_the_window_a_second_start_shows(bootstrap, boot_main, monkeypatch):
    monkeypatch.setattr(bootstrap, "is_installed", lambda: False)
    bootstrap.main()
    assert boot_main == ["window", "worker", ("a second start", False), ("show",), ("launch", True)]


def test_an_installed_tree_is_launched_with_the_folder_let_go(bootstrap, boot_main, monkeypatch):
    monkeypatch.setattr(bootstrap, "is_installed", lambda: True)

    class Gone(BaseException):
        """macOS' launch never returns: it becomes the launcher."""
    launch = bootstrap.launch
    if hasattr(bootstrap, "BUNDLED_RUNTIME") and "macos" in bootstrap.__name__:
        def become():
            launch()
            raise Gone
        monkeypatch.setattr(bootstrap, "launch", become)
        with pytest.raises(Gone):
            bootstrap.main()
    else:
        bootstrap.main()
    assert boot_main == [("launch", True)]


def test_a_set_up_that_failed_lets_the_next_start_be_one(bootstrap, monkeypatch):
    """Its window says to start Sautium again, and holds nothing by then."""
    from unittest import mock
    from desktop.one_launcher import OneLauncher
    monkeypatch.setattr(bootstrap, "tk", mock.MagicMock())
    monkeypatch.setattr(bootstrap, "_label", mock.MagicMock())
    monkeypatch.setattr(bootstrap, "_button", mock.MagicMock(), raising=False)
    bootstrap.ROOT.mkdir(parents=True, exist_ok=True)
    window = mock.MagicMock(one=OneLauncher(bootstrap.ROOT))
    assert window.one.take()
    bootstrap.BootstrapWindow._on_error(window, "no network")
    next_start = OneLauncher(bootstrap.ROOT)
    assert next_start.take()
    next_start.let_go()


def test_what_the_setup_runs_ends_with_its_window(bootstrap, tmp_path, monkeypatch):
    """The X freed the folder and left pip, or a git, writing into it beside
    the next start. What a child started ends too, and no other is started."""
    started, real, asked = tmp_path / "started", subprocess.run, []
    child = tmp_path / "child.sh"
    child.write_text(f"#!/bin/sh\nsleep 60 &\necho $! > {started}.new; mv {started}.new {started}\nwait\n")
    child.chmod(0o755)

    def run(cmd, **how):
        if cmd[0] != "taskkill":
            return real(cmd, **how)
        asked.append(cmd)               # Windows' own way to end a process with its children
        for process in [*psutil.Process(int(cmd[-1])).children(recursive=True), psutil.Process(int(cmd[-1]))]:
            with contextlib.suppress(psutil.NoSuchProcess):     # its child killed, the parent ends by itself
                process.kill()
    monkeypatch.setattr(subprocess, "run", run)
    how = {"env": dict(os.environ)} if "windows" in bootstrap.__name__ else {}
    ended = []

    def worker():
        try:
            bootstrap.run_streamed([child], lambda line: None, **how)
        except RuntimeError as exc:
            ended.append(str(exc))
    thread = threading.Thread(target=worker)
    thread.start()
    while not started.exists():
        assert thread.is_alive()
        threading.Event().wait(0.02)
    grandchild = psutil.Process(int(started.read_text()))
    bootstrap.CHILD.end()
    thread.join(10)
    assert not thread.is_alive() and "failed" in ended[0]
    psutil.wait_procs([grandchild], timeout=10)
    assert not grandchild.is_running() or grandchild.status() == psutil.STATUS_ZOMBIE
    assert [cmd[:4] for cmd in asked] == ([["taskkill", "/T", "/F", "/PID"]] if "windows" in bootstrap.__name__ else [])
    with pytest.raises(RuntimeError, match="window was closed"):
        bootstrap.run_streamed([child], lambda line: None, **how)
    bootstrap.CHILD.end()               # nothing runs: nothing to end


def test_a_start_beside_a_launcher_sets_nothing_up(bootstrap, boot_main, monkeypatch):
    """The set-up over a running launcher took its runtime and its tree from
    under it: a newer app opened while the older one sat in the tray."""
    from desktop.one_launcher import OneLauncher
    monkeypatch.setattr(bootstrap, "is_installed", lambda: pytest.fail("looked past the launcher that runs"))
    bootstrap.ROOT.mkdir(parents=True, exist_ok=True)
    running = OneLauncher(bootstrap.ROOT)
    running.take()
    shown = threading.Event()
    running.watch(shown.set)
    try:
        bootstrap.main()
        assert shown.wait(10) and boot_main == []
    finally:
        running.let_go()
    assert not list((bootstrap.PAYLOAD / "desktop").glob("__pycache__"))      # a signed bundle


# -- a start that was cut ----------------------------------------------------------------

@pytest.fixture
def installed(bootstrap, origin, monkeypatch):
    """The node's tree checked out by the bootstrap, and `work`, the worker
    run to its end: its window's words. The packages are the one step stood
    in for."""
    publish(origin, "v0.2.0")
    bootstrap.ROOT.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(bootstrap, "DEPS_MARKER", bootstrap.ROOT / "deps")
    monkeypatch.setattr(bootstrap, "install_deps",
                        lambda report, tree=bootstrap.APP_DIR: bootstrap.DEPS_MARKER.write_text("deps"))
    monkeypatch.setattr(bootstrap, "deps_current", lambda tree=None: bootstrap.DEPS_MARKER.exists(), raising=False)
    monkeypatch.setattr(bootstrap, "requirements_hash", lambda tree=None: "deps", raising=False)
    monkeypatch.setattr(bootstrap, "runtime_current", lambda: True, raising=False)

    def work():
        said, threads, real = [], [], threading.Thread
        with monkeypatch.context() as m:
            m.setattr(bootstrap.threading, "Thread", lambda **kw: threads.append(real(**kw)) or threads[-1])
            bootstrap.start_worker(types.SimpleNamespace(post=lambda kind, payload=None: said.append((kind, payload))))
        threads[0].join(60)
        return said
    assert work()[-1] == ("done", None)
    assert bootstrap.is_installed() and bootstrap.tree_is_clone()
    return work


def _release_ahead(bootstrap, origin):
    """A newer release, its commit in the node's repository, not checked out."""
    (origin.seed / "desktop" / "requirements.txt").write_text("released again\n")
    git(origin.seed, "commit", "-qam", "the next release")
    git(origin.seed, "push", "-q", "origin", "HEAD:main")
    git(bootstrap.APP_DIR, "fetch", "-q", "origin", "main")
    return git(origin.seed, "rev-parse", "HEAD")


def _cut(bootstrap, come_from, to):
    import json
    git_dir = bootstrap.APP_DIR / ".git"
    (git_dir / "index.lock").write_text("")
    (git_dir / "sautium-move").write_text(json.dumps({"from": come_from, "to": to, "name": "v0.3.0"}))
    (bootstrap.APP_DIR / "desktop" / "build_common.py").write_text("half of each\n")


def test_an_update_that_was_cut_is_finished_before_the_launcher_starts(bootstrap, installed, origin, monkeypatch):
    new = _release_ahead(bootstrap, origin)
    _cut(bootstrap, origin.tip, new)
    assert bootstrap.tree_cut() and not bootstrap.is_installed()
    git(origin.seed, "remote", "set-url", "origin", "/nowhere")       # and no network for it
    Path(origin.url).rename(origin.url + ".away")
    said = installed()
    assert ("status", "Finishing an update that was cut short…") in said and said[-1] == ("done", None)
    assert git(bootstrap.APP_DIR, "rev-parse", "HEAD") == new
    assert git(bootstrap.APP_DIR, "status", "--porcelain", "--untracked-files=no") == ""
    assert not bootstrap.tree_cut() and bootstrap.is_installed()


def test_a_tree_that_can_be_neither_version_is_said_and_never_launched(bootstrap, installed, origin):
    _cut(bootstrap, "b" * 40, "c" * 40)
    kind, words = installed()[-1]
    assert kind == "error" and words.startswith("An update was cut short, and Sautium's files are of two versions.")
    assert not bootstrap.is_installed()


def test_a_first_checkout_that_was_cut_is_no_clone_and_is_made_again(bootstrap, installed, origin):
    """git writes HEAD's commit last: files on the disk, requirements.txt
    among them, passed for a clone (until 2026-12-23)."""
    shutil.rmtree(bootstrap.APP_DIR / ".git")
    git(bootstrap.APP_DIR, "init", "-q")
    git(bootstrap.APP_DIR, "config", "remote.origin.url", origin.url)
    bootstrap.PAYLOAD_SEEN.unlink()
    _cut(bootstrap, None, "c" * 40)
    assert not bootstrap.tree_is_clone() and not bootstrap.is_installed()
    assert installed()[-1] == ("done", None)
    assert git(bootstrap.APP_DIR, "rev-parse", "HEAD") == origin.tip and bootstrap.is_installed()


def test_a_bundled_copy_that_was_cut_is_no_installed_tree_and_keeps_the_nodes_data(bootstrap, installed, origin,
                                                                                    monkeypatch):
    """The copy's stamp was laid among its folders: half a copy was a whole
    one at the next start, and the data set aside for it was lost to the one
    after (until 2026-12-23)."""
    Path(origin.url).rename(origin.url + ".away")
    shutil.rmtree(bootstrap.APP_DIR / ".git")
    key = bootstrap.APP_DIR / "backend" / "data" / ".node_key"
    key.parent.mkdir(parents=True)
    key.write_text("the node's")
    (bootstrap.PAYLOAD / "backend" / "data").mkdir()        # the copy brings a folder of its own
    copy2, copytree, laid = shutil.copy2, shutil.copytree, []

    def fills(source, target, **kw):
        if len(laid) == 3:
            raise OSError(28, "No space left on device")
        laid.append(target)
        return copy2(source, target, **kw)
    with monkeypatch.context() as full:
        full.setattr(shutil, "copy2", fills)
        full.setattr(shutil, "copytree", lambda src, dst, symlinks=False, ignore=None, copy_function=None, *a, **kw:
                     copytree(src, dst, symlinks, ignore, fills, *a, **kw))
        for _ in range(2):          # the second start finds what the first left
            laid.clear()
            assert installed()[-1][0] == "error"
            assert not bootstrap.is_installed()
    assert installed()[-1] == ("done", None)
    assert key.read_text() == "the node's" and not bootstrap.DATA_ASIDE.exists()
    assert (bootstrap.APP_DIR / "desktop" / "updater.py").exists() and bootstrap.is_installed()
    assert sorted(p.name for p in bootstrap.ROOT.iterdir() if p.name.endswith(".new")) == []


def test_the_key_an_older_bootstrap_left_aside_comes_back(bootstrap, installed):
    """Until 0.3.22 it was moved out of a copy's way, and the start was cut."""
    bootstrap.DATA_ASIDE.mkdir()
    (bootstrap.DATA_ASIDE / ".node_key").write_text("the node's")
    assert not bootstrap.is_installed() and installed()[-1] == ("done", None)
    assert (bootstrap.DATA / ".node_key").read_text() == "the node's" and bootstrap.is_installed()


ROADS = ["a checkout over the copy", "a copy over the copy", "the launcher's checkout of the copy",
         "one cut, then a start with no network", "one cut, then a start", "an update", "a cut update",
         "a reinstall", "a first checkout that cannot be finished"]


@pytest.mark.parametrize("road", ROADS)
def test_what_git_ignores_in_the_code_outlives_every_road(bootstrap, origin, monkeypatch, request, road):
    """A provider plugin of the owner's own, the peer surface's key. A copy
    laid over another took all but the key with the folder, and so did a start
    with no network after the launcher was cut making the copy a checkout."""
    from desktop import config_manager, updater, utils
    app, ignored = bootstrap.APP_DIR, DESKTOP.parent / ".gitignore"
    monkeypatch.setattr(utils, "get_project_root", lambda: app)
    monkeypatch.setattr(config_manager, "get_data_dir", lambda: bootstrap.ROOT)
    monkeypatch.setattr(updater, "REPOSITORY", origin.url)
    shutil.copy2(ignored, origin.seed / ".gitignore")
    (origin.seed / "desktop" / "release_signers").write_text(origin.key.line() + "\n")
    git(origin.seed, "add", ".")
    git(origin.seed, "commit", "-qm", "v0.2.0")
    origin.tip = git(origin.seed, "rev-parse", "HEAD")
    git(origin.seed, "push", "-q", "origin", "HEAD:main")
    installed = request.getfixturevalue("installed")

    def offline(away=True):
        here = Path(origin.url), Path(origin.url + ".away")
        here[not away].rename(here[away])

    if road not in ("an update", "a cut update", "a reinstall"):        # from a checkout; the others, from a copy
        shutil.rmtree(app / ".git")
        offline()
        assert installed()[-1] == ("done", None) and bootstrap.installed_build_id()
        offline(False)
    named = [line.strip("/") + "/mine.py" * line.endswith("/") for line in ignored.read_text().splitlines()
             if line.strip("/").startswith(("backend/", "desktop/", "mcp/"))]
    kept = [name.replace("*", "x") for name in named] + ["backend/streaming/providers/mine/__init__.py"]
    assert len(kept) > 8
    for name in kept:
        (app / name).parent.mkdir(parents=True, exist_ok=True)
        (app / name).write_text("the owner's\n")

    theirs = bootstrap.ROOT.parent / "theirs"
    theirs.mkdir()
    (theirs / "keep.txt").write_text("a person's\n")
    (app / "backend" / "linked").symlink_to(theirs)
    monkeypatch.setattr(os.path, "islink", lambda path: False)     # a junction, to os.walk

    if road.startswith("a copy over"):
        installer(bootstrap.PAYLOAD, "0.3.0")
        offline()
    elif "one cut" in road:
        with monkeypatch.context() as during:
            during.setattr(updater, "_flush", lambda *a: (_ for _ in ()).throw(updater.UpdateError("cut")))
            assert updater.check_for_updates() is None
        (app / ".git" / "index.lock").write_text("")
        if "no network" in road:
            offline()
        assert bootstrap.is_installed()             # nothing to set up: the launcher starts, and mends its tree
        assert updater.tree_cut() and updater.settle() is None
        survey = updater.check_for_updates()
        assert survey is None if "no network" in road else survey.installed.name == "v0.2.0"
    elif road.startswith("the launcher"):
        assert updater.check_for_updates().installed.name == "v0.2.0" and bootstrap.tree_is_clone()
    elif road == "a first checkout that cannot be finished":
        (app / ".sautium_build").unlink()
        git(app, "init", "-q")
        _cut(bootstrap, None, "c" * 40)
        offline()
    elif road == "a checkout over the copy":
        bootstrap.PAYLOAD.joinpath(".sautium_build").write_text("0.2.0+another\n")
    else:
        _new_release(origin, "v0.3.0", orphan=road == "a reinstall")
        if road == "a reinstall":
            installer(bootstrap.PAYLOAD, "0.3.0")
        else:
            assert updater.check_for_updates().offered.name == "v0.3.0"
            if road == "a cut update":
                _cut(bootstrap, git(app, "rev-parse", "HEAD"), origin.tip)
            else:
                assert updater.reset_to_release()[1].name == "v0.3.0"
    assert bootstrap.is_installed() or installed()[-1] == ("done", None) and bootstrap.is_installed()
    assert [name for name in kept if not (app / name).exists()] == []
    assert (theirs / "keep.txt").read_text() == "a person's\n"
    if road in ("a copy over the copy", "one cut, then a start with no network",
                "a first checkout that cannot be finished"):
        assert not bootstrap.tree_is_clone() and bootstrap.installed_build_id() == bootstrap.bundle_build_id()
    else:
        assert git(app, "rev-parse", "HEAD") == origin.tip


def test_a_macs_runtime_is_laid_whole_or_not_at_all(macos, tmp_path, monkeypatch):
    """Its stamp was copied with the rest: a disk that filled left a runtime
    the next start called current (until 2026-12-23)."""
    tmp_path = tmp_path / "mac"
    monkeypatch.setattr(macos, "BUNDLED_RUNTIME", tmp_path / "bundle")
    monkeypatch.setattr(macos, "RUNTIME_DIR", tmp_path / "runtime")
    monkeypatch.setattr(macos, "LEGACY_VENV", tmp_path / "venv")
    monkeypatch.setattr(macos, "DEPS_MARKER", tmp_path / "runtime" / "deps")
    monkeypatch.setattr(macos, "log", lambda line: None)
    (tmp_path / "bundle" / "bin").mkdir(parents=True)
    (tmp_path / "bundle" / macos.RUNTIME_STAMP).write_text("3.12")
    (tmp_path / "bundle" / "bin" / "python3.12").write_text("python")
    copytree = shutil.copytree

    def fills(source, target, **kw):
        if Path(source).name == "python3.12":
            raise OSError(28, "No space left on device")
        return shutil.copy2(source, target, **kw)
    with monkeypatch.context() as full:
        full.setattr(shutil, "copytree", lambda src, dst, symlinks=False, ignore=None, copy_function=None, *a, **kw:
                     copytree(src, dst, symlinks, ignore, fills, *a, **kw))
        with pytest.raises((OSError, shutil.Error)):
            macos.install_runtime(lambda s: None)
    assert not macos.runtime_current() and [p.name for p in tmp_path.iterdir()] == ["bundle"]
    macos.install_runtime(lambda s: None)
    assert macos.runtime_current() and (tmp_path / "runtime" / "bin" / "python3.12").read_text() == "python"


# -- a power cut (POWER-CUT-1) ------------------------------------------------------------

@pytest.fixture
def packages(bootstrap, tmp_path, monkeypatch):
    """The launcher's runtime, and pip as a stand-in that lays one file into
    it and notes what it was asked; `ends` raises in its place."""
    runtime = tmp_path / "runtime"
    (runtime / "Lib").mkdir(parents=True)
    monkeypatch.setattr(bootstrap, "RUNTIME_DIR", runtime)
    monkeypatch.setattr(bootstrap, "DEPS_MARKER", runtime / ".launcher_deps")
    if isinstance(bootstrap.RUNTIME_STAMP, Path):       # Windows': its key names the runtime too
        monkeypatch.setattr(bootstrap, "RUNTIME_STAMP", runtime / "runtime.version")
        bootstrap.RUNTIME_STAMP.write_text("3.12")
    bootstrap.ROOT.mkdir(parents=True, exist_ok=True)
    pip = types.SimpleNamespace(asked=[], ends=None, laid=runtime / "Lib" / "aiohttp.py", runtime=runtime)

    def pip_install(args, report):
        pip.asked.append([str(arg) for arg in args])
        pip.laid.write_text("# a package\n" * 500)
        if pip.ends is not None:
            raise pip.ends
    monkeypatch.setattr(bootstrap, "pip_install", pip_install)
    return pip


def test_the_launchers_packages_are_on_the_disk_before_their_marker(bootstrap, packages, monkeypatch):
    """The marker went out by its own rename's journal, the packages came back
    full of zeros: the launcher ended at its first import, at every start."""
    disk = Disk(monkeypatch)
    bootstrap.install_deps(lambda line: None, bootstrap.PAYLOAD)
    assert packages.laid.exists() and disk.unwritten(packages.runtime) == []
    bootstrap.install_deps(lambda line: None, bootstrap.PAYLOAD)
    assert len(packages.asked) == 1


def test_a_pip_of_the_set_up_that_was_cut_lays_every_package_anew(bootstrap, packages):
    bootstrap.install_deps(lambda line: None, bootstrap.PAYLOAD)
    (bootstrap.PAYLOAD / "desktop" / "requirements.txt").write_text("another release's\n")
    packages.ends = PowerCut()
    with pytest.raises(PowerCut):
        bootstrap.install_deps(lambda line: None, bootstrap.PAYLOAD)
    packages.ends = None
    bootstrap.install_deps(lambda line: None, bootstrap.PAYLOAD)
    assert ["--ignore-installed" in asked for asked in packages.asked] == [True, False, True]
    bootstrap.install_deps(lambda line: None, bootstrap.PAYLOAD)
    assert len(packages.asked) == 3


def test_a_pip_that_ended_by_itself_leaves_the_packages_that_stand(bootstrap, packages, monkeypatch):
    """No network: what is there is whole, the last release's. A window closed
    under pip ended it as a cut does."""
    bootstrap.install_deps(lambda line: None, bootstrap.PAYLOAD)
    held = bootstrap.DEPS_MARKER.read_text()
    (bootstrap.PAYLOAD / "desktop" / "requirements.txt").write_text("another release's\n")
    packages.ends = RuntimeError("no network")
    with pytest.raises(RuntimeError, match="no network"):
        bootstrap.install_deps(lambda line: None, bootstrap.PAYLOAD)
    assert bootstrap.DEPS_MARKER.read_text() == held
    monkeypatch.setattr(bootstrap.CHILD, "over", True)
    with pytest.raises(RuntimeError, match="no network"):
        bootstrap.install_deps(lambda line: None, bootstrap.PAYLOAD)
    assert not bootstrap.DEPS_MARKER.exists()


def test_the_bundled_copy_is_on_the_disk_before_its_stamp(bootstrap, monkeypatch):
    disk = Disk(monkeypatch)
    bootstrap.APP_DIR.mkdir(parents=True)
    bootstrap.copy_payload(lambda line: None)
    assert (bootstrap.APP_DIR / "desktop" / "updater.py").stat().st_size > 10_000
    assert disk.unwritten(bootstrap.APP_DIR) == []


def test_a_power_cut_as_a_macs_runtime_gets_its_folder_leaves_it_whole(macos, tmp_path, monkeypatch):
    monkeypatch.setattr(macos, "BUNDLED_RUNTIME", tmp_path / "bundle")
    monkeypatch.setattr(macos, "RUNTIME_DIR", tmp_path / "mac" / "runtime")
    monkeypatch.setattr(macos, "LEGACY_VENV", tmp_path / "venv")
    monkeypatch.setattr(macos, "DEPS_MARKER", tmp_path / "mac" / "runtime" / "deps")
    monkeypatch.setattr(macos, "log", lambda line: None)
    (tmp_path / "mac").mkdir()
    (tmp_path / "bundle" / "bin").mkdir(parents=True)
    (tmp_path / "bundle" / macos.RUNTIME_STAMP).write_text("3.12")
    (tmp_path / "bundle" / "bin" / "python3.12").write_text("python\n" * 500)
    disk = Disk(monkeypatch)
    disk.dies_at = "runtime"
    with pytest.raises(PowerCut):
        macos.install_runtime(lambda line: None)
    disk.comes_back(tmp_path / "mac")
    macos.install_runtime(lambda line: None)
    assert (tmp_path / "mac" / "runtime" / "bin" / "python3.12").read_text() == "python\n" * 500
