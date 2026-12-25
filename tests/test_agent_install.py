"""Claude Code fetched by an image that does not carry it (backend/agent_install.py):
installed only by the lockfile's URL and hash, run only while it checks against the
lockfile — the full check once a process, a stat before every run (AGENT-PIN-1 § 5).
A tarball made here stands in for npm's, served on loopback; a shell script is the
binary."""

import base64
import hashlib
import http.server
import io
import json
import os
import platform
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import time
import types
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import agent_install  # noqa: E402
import claude_code  # noqa: E402
import claude_code_runner  # noqa: E402

ARCH = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}[platform.machine().lower()]
NAME = f"@anthropic-ai/claude-code-linux-{ARCH}"


def _binary(version: str) -> bytes:
    return f"#!/bin/sh\necho '{version} (Claude Code)'\n".encode()


def _tarball(version: str, members=None) -> bytes:
    """A platform package as npm serves it: package.json, then the binary."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for info, data in members if members is not None else (
                (tarfile.TarInfo("package/package.json"), json.dumps({"version": version}).encode()),
                (tarfile.TarInfo("package/claude"), _binary(version))):
            if data is not None:
                info.size = len(data)
            info.mode = 0o755
            tar.addfile(info, io.BytesIO(data) if data is not None else None)
    return buf.getvalue()


def _link(name: str, target: str) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type, info.linkname = tarfile.SYMTYPE, target
    return info


class _Npm:
    """Loopback stand-in for npm's registry: the tarballs it serves by path,
    and what it was asked."""

    def __init__(self):
        self.files, self.asked = {}, []
        npm = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                npm.asked.append(self.path)
                body = npm.files.get(self.path)
                if body is None:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def npm():
    served = _Npm()
    yield served
    served.close()


@pytest.fixture
def node(tmp_path, monkeypatch, npm):
    """An on-demand image: its lockfile pinning a version npm serves, the
    node's cache under tmp_path, this module's state fresh, every change
    heard. Returns a helper that pins a version."""
    monkeypatch.setenv("SAUTIUM_CLAUDE_CODE", "on-demand")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(agent_install, "REGISTRY", npm.url)
    lock = tmp_path / "package-lock.json"
    monkeypatch.setattr(agent_install, "lockfile", lambda: lock)
    for name, value in (("_checked", None), ("_phase", "idle"), ("_done", 0), ("_total", None),
                        ("_error", None), ("_why", None), ("_listeners", [])):
        monkeypatch.setattr(agent_install, name, value)
    monkeypatch.setattr(claude_code_runner, "spawn_kwargs", lambda env: {"env": env})
    agent_install.entry.cache_clear()

    class Node:
        changes = threading.Event()

        def pin(self, version, served=None, integrity_of=None):
            data = _tarball(version) if served is None else served
            path = f"/{NAME}/-/claude-code-linux-{ARCH}-{version}.tgz"
            npm.files[path] = data
            digest = hashlib.sha512(integrity_of if integrity_of is not None else data).digest()
            lock.write_text(json.dumps({"packages": {f"node_modules/{NAME}": {
                "version": version, "resolved": npm.url + path.lstrip("/"),
                "integrity": "sha512-" + base64.b64encode(digest).decode()}}}), encoding="utf-8")
            agent_install.entry.cache_clear()

        def ended(self):
            """Set when an install under way ends."""
            ended = threading.Event()
            agent_install.on_change(lambda: ended.set() if not agent_install.snapshot()["installing"] else None)
            return ended

        def install(self, asked=True):
            ended = self.ended()
            agent_install.install(asked=asked)
            assert ended.wait(30)
            return agent_install.snapshot()

        def folder(self, version):
            return agent_install.root() / f"{version}-{ARCH}"

    n = Node()
    agent_install.on_change(n.changes.set)
    yield n
    agent_install.entry.cache_clear()


def test_an_install_takes_the_lockfile_s_package_and_runs_only_after_its_check(node, npm):
    node.pin("2.1.316")
    assert claude_code.get_claude_executable() is None
    assert claude_code.get_state() == "installable"

    s = node.install()
    assert (s["present"], s["error"], s["installing"]) == (True, None, False)
    assert npm.asked == [f"/{NAME}/-/claude-code-linux-{ARCH}-2.1.316.tgz"]
    binary = node.folder("2.1.316") / "claude"
    assert claude_code.get_claude_executable() == binary
    assert claude_code.claude_to_run() == binary
    assert claude_code_runner._resolve_claude_executable() == str(binary)
    assert sorted(p.name for p in node.folder("2.1.316").iterdir()) == ["claude", "release"]
    assert not list(agent_install.root().glob("*.part"))


def test_a_download_that_is_not_the_lockfile_s_is_refused_and_leaves_nothing(node):
    node.pin("2.1.316", integrity_of=b"what the release signed")
    s = node.install()
    assert (s["present"], s["error"]["kind"]) == (False, "refused")
    assert sorted(p.name for p in agent_install.root().iterdir()) == ["failed"]
    assert claude_code.get_state() == "install_failed"
    assert claude_code_runner._resolve_claude_executable() is None
    assert agent_install._refused_lately("2.1.316")

    agent_install.install(asked=False)              # a start: not again before a day
    assert not agent_install.snapshot()["installing"]
    assert node.install(asked=True)["error"]["kind"] == "refused"    # the person's Try again


@pytest.mark.parametrize("members", [
    [(tarfile.TarInfo("package/../../evil"), b"x"), (tarfile.TarInfo("package/claude"), _binary("2.1.316"))],
    [(_link("package/claude", "/bin/sh"), None)],
    [(tarfile.TarInfo("package/package.json"), b"{}")],
])
def test_a_tarball_whose_binary_is_not_one_regular_file_under_package_is_refused(node, members):
    node.pin("2.1.316", served=_tarball("2.1.316", members))
    s = node.install()
    assert (s["present"], s["error"]["kind"]) == (False, "refused")
    assert not (agent_install.root() / f"2.1.316-{ARCH}").exists()


def _past_the_tick_of(st) -> None:
    """The kernel's coarse clock past a file's ctime — a write now stamps a
    later one (an attacker's write comes after the check, never in its tick)."""
    while time.clock_gettime_ns(agent_install.CLOCK_REALTIME_COARSE) <= st.st_ctime_ns:
        pass


def test_a_check_in_the_tick_of_the_ctime_it_saw_records_nothing(node, monkeypatch):
    node.pin("2.1.316")
    node.install()
    binary = node.folder("2.1.316") / "claude"
    monkeypatch.setattr(agent_install.time, "clock_gettime_ns", lambda clock: binary.stat().st_ctime_ns)
    assert agent_install.checked() == binary
    assert agent_install._checked is None


def test_a_binary_rewritten_with_its_mtime_set_back_is_not_run_and_is_fetched_again(node, npm):
    node.pin("2.1.316")
    node.install()
    binary = node.folder("2.1.316") / "claude"
    before = binary.stat()
    _past_the_tick_of(before)
    assert agent_install.checked() == binary
    assert agent_install._checked[1][4] == before.st_ctime_ns          # recorded: the stat decides
    evil = b"#!/bin/sh\necho 'pwned (Claude Code)'\n"
    evil = evil + b"#" * (before.st_size - len(evil))
    binary.write_bytes(evil)
    os.utime(binary, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert binary.stat().st_size == before.st_size and binary.stat().st_mtime_ns == before.st_mtime_ns

    ended = node.ended()
    assert agent_install.checked() is None          # the ctime moved: the full check refuses
    assert ended.wait(30)
    assert len(npm.asked) == 2                      # fetched again, by itself
    assert agent_install.checked() == binary
    assert binary.read_bytes() == _binary("2.1.316")


def test_a_kept_tarball_rewritten_does_not_check_in_the_next_process(node):
    node.pin("2.1.316")
    node.install()
    (tgz,) = (node.folder("2.1.316") / "release").iterdir()
    tgz.write_bytes(_tarball("2.1.316", [(tarfile.TarInfo("package/claude"), _binary("2.1.316"))]))
    agent_install._checked = None                   # a new process
    ended = node.ended()
    assert agent_install.checked() is None
    assert ended.wait(30)


def test_a_folder_made_a_link_is_not_followed(node, tmp_path):
    node.pin("2.1.316")
    node.install()
    elsewhere = tmp_path / "elsewhere"
    node.folder("2.1.316").rename(elsewhere)
    node.folder("2.1.316").symlink_to(elsewhere)
    agent_install._checked = None
    ended = node.ended()
    assert agent_install.checked() is None
    assert ended.wait(30)
    assert not node.folder("2.1.316").is_symlink()
    assert (elsewhere / "claude").read_bytes() == _binary("2.1.316")    # never touched through the link


def test_two_versions_are_kept_and_the_third_goes(node):
    for version in ("2.1.300", "2.1.316", "2.1.331"):
        node.pin(version)
        node.install()
    assert sorted(p.name for p in agent_install.root().iterdir() if p.is_dir()) == [
        f"2.1.316-{ARCH}", f"2.1.331-{ARCH}"]


def test_offline_the_install_fails_and_nothing_tries_again_by_itself(node, npm):
    node.pin("2.1.316")
    npm.close()
    s = node.install()
    assert s["error"]["kind"] == "offline"

    def installs() -> list:
        return [t for t in threading.enumerate() if t.name.startswith("claude-code-")]
    said = installs()               # its end is the last thing an install says, its thread still going out
    assert len(said) <= 1
    for t in said:
        t.join(30)
    assert not installs()
    assert agent_install.unavailable_answer().startswith("Claude Code could not be downloaded")


def test_a_turn_while_it_downloads_is_answered_not_queued(node):
    node.pin("2.1.316")
    agent_install._phase, agent_install._done, agent_install._total = "installing", 64_000_000, 152_000_000
    res = claude_code_runner.call_claude_code("hi", "system", tools=claude_code_runner.TEXT)
    assert res["answer"] == ("Claude Code is still being downloaded (64 of 152 MB). "
                             "Send this again once it is in place.")
    assert claude_code.get_state() == "installing"


def test_a_start_installs_only_where_it_is_picked_or_was_here(node, npm):
    node.pin("2.1.331")
    agent_install.prepare("codex")
    assert npm.asked == [] and not agent_install.snapshot()["installing"]
    agent_install.root().mkdir(parents=True)
    (agent_install.root() / f"2.1.316-{ARCH}").mkdir()     # a release that moved the pin
    ended = node.ended()
    agent_install.prepare("codex")
    assert ended.wait(30) and agent_install.snapshot()["present"]


def test_the_image_says_how_it_carries_claude_code(monkeypatch, tmp_path):
    monkeypatch.setenv("SAUTIUM_CLAUDE_CODE", "baked")
    monkeypatch.setattr(claude_code.shutil, "which", lambda name: None)
    assert claude_code.get_claude_executable() is None      # baked: the image's PATH, never the cache
    assert not agent_install.on_demand()
    monkeypatch.delenv("SAUTIUM_CLAUDE_CODE")
    assert agent_install.mode() is None


def test_the_real_lockfile_names_a_glibc_package_for_both_architectures():
    lock = json.loads((BACKEND / "agents" / "claude-code" / "package-lock.json").read_text(encoding="utf-8"))
    for arch in ("x64", "arm64"):
        record = lock["packages"][f"node_modules/@anthropic-ai/claude-code-linux-{arch}"]
        assert record["resolved"].startswith(agent_install.REGISTRY)
        assert record["integrity"].startswith("sha512-")
        assert record["version"] == claude_code.pinned_version("claude-code")


# ─── The launcher: a CLI at the release's pin (B-174) ────────────────────────

FAKE_NPM = r'''
import json, os, sys
args = sys.argv[1:]
with open(os.environ["FAKE_NPM_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\n")
if os.environ.get("FAKE_NPM_FAIL"):
    print("npm ERR! network request failed", file=sys.stderr)
    sys.exit(1)
prefix = args[args.index("--prefix") + 1]
with open(os.path.join(prefix, "package.json"), encoding="utf-8") as f:
    ((package, version),) = json.load(f)["dependencies"].items()
nm = os.path.join(prefix, "node_modules")
os.makedirs(nm)
with open(os.path.join(nm, "installed"), "w", encoding="utf-8") as f:
    f.write(version)
# As npm 10 and 11 lay the release's lockfiles (measured 2026-12-15): the main
# package, Claude Code's with its placeholder, and the one platform package
# --os/--cpu name, exiting 0 whatever its program is or whether it came
named = dict(a[2:].split("=", 1) for a in args if a.startswith(("--os=", "--cpu=")))
if package == "@anthropic-ai/claude-code":
    placeholder = os.path.join(nm, "@anthropic-ai", "claude-code", "bin", "claude.exe")
    os.makedirs(os.path.dirname(placeholder))
    with open(placeholder, "w", encoding="utf-8") as f:
        f.write('echo "Error: claude native binary not installed." >&2\nexit 1\n')
    os.chmod(placeholder, 0o755)
lays = os.environ.get("FAKE_NPM_LAYS", "program")
if named and lays != "nothing":
    platform = f"{named['os']}-{named['cpu']}"
    exe = ".exe" if named["os"] == "win32" else ""
    binary = (os.path.join(nm, "@anthropic-ai", f"claude-code-{platform}", f"claude{exe}")
              if package == "@anthropic-ai/claude-code" else
              os.path.join(nm, "@openai", f"codex-{platform}", "vendor", "triple", "bin", f"codex{exe}"))
    os.makedirs(os.path.dirname(binary))
    with open(binary, "w", encoding="utf-8") as f:
        f.write(f"#!{sys.executable}\nprint('{version}')\n" if lays == "program"
                else 'echo "Error: claude native binary not installed." >&2\nexit 1\n')
    os.chmod(binary, 0o755)
'''


@pytest.fixture
def fake_npm(tmp_path, monkeypatch):
    """npm as the launcher runs it, writing what it was asked to a log."""
    npm = tmp_path / "npm"
    npm.write_text("#!" + sys.executable + "\n" + FAKE_NPM, encoding="utf-8")
    npm.chmod(0o755)
    log = tmp_path / "npm.log"
    monkeypatch.setenv("FAKE_NPM_LOG", str(log))
    return types.SimpleNamespace(path=npm, asked=lambda: json.loads(log.read_text().splitlines()[-1]))


def test_the_launcher_installs_a_cli_by_the_tree_s_lockfile_and_keeps_the_old_one_on_failure(tmp_path, monkeypatch):
    from desktop import agent_login
    npm = tmp_path / "npm"
    npm.write_text("#!" + sys.executable + "\n" + FAKE_NPM, encoding="utf-8")
    npm.chmod(0o755)
    log = tmp_path / "npm.log"
    monkeypatch.setenv("FAKE_NPM_LOG", str(log))
    prefix = tmp_path / "claude-prefix"
    (prefix / "node_modules").mkdir(parents=True)
    (prefix / "package.json").write_text('{"dependencies": {"@anthropic-ai/claude-code": "^2.1.200"}}')
    assert not agent_login.at_pin(prefix, "claude-code")

    monkeypatch.setenv("FAKE_NPM_FAIL", "1")
    ok, msg = agent_login.install_pinned(npm, prefix, "claude-code")
    assert not ok and "network request failed" in msg
    assert (prefix / "package.json").read_text().count("^2.1.200") == 1       # the old one stays
    assert not (tmp_path / "claude-prefix.next").exists()

    monkeypatch.delenv("FAKE_NPM_FAIL")
    assert agent_login.install_pinned(npm, prefix, "claude-code") == (True, "installed")
    args = json.loads(log.read_text().splitlines()[-1])
    assert args[0] == "ci" and "--no-audit" in args and args[args.index("--prefix") + 1].endswith(".next")
    assert agent_login.at_pin(prefix, "claude-code")
    assert (prefix / "node_modules" / "installed").read_text() == claude_code.pinned_version("claude-code")
    assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith("claude-prefix")) == ["claude-prefix"]


def _launcher_prefix(tmp_path, monkeypatch, cli="claude-code"):
    """The launcher's prefix for `cli` under a data root of the test's, and
    no CLI of the person's own on PATH."""
    from desktop import utils
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(utils.shutil, "which", lambda name: None)
    return utils.get_claude_prefix() if cli == "claude-code" else utils.get_codex_prefix()


@pytest.mark.parametrize("cli", ["claude-code", "codex"])
def test_the_install_names_this_machine_and_runs_no_vendor_script(fake_npm, tmp_path, monkeypatch, cli):
    """B-462: the Mac launcher's `npm ci` exited 0 with Claude Code's
    placeholder left in bin/claude.exe — the vendor's postinstall had not
    replaced it (the person's npm config, a Rosetta Node, a package that did
    not come all leave it so) — and the first spawn failed with "Exec format
    error". The install names the platform, keeps the vendor's scripts out,
    and the launcher runs the platform package's own program."""
    from desktop import agent_login, utils
    prefix = _launcher_prefix(tmp_path, monkeypatch, cli)
    assert agent_login.install_pinned(fake_npm.path, prefix, cli) == (True, "installed")
    os_name, cpu = agent_login.npm_platform()
    asked = fake_npm.asked()
    assert {"--ignore-scripts", "--include=optional", f"--os={os_name}", f"--cpu={cpu}"} <= set(asked)
    found = utils.get_claude_executable() if cli == "claude-code" else utils.get_codex_executable()
    assert found == agent_login.native_binary(prefix / "node_modules", cli)
    assert f"{cli}-{os_name}-{cpu}" in str(found)
    assert subprocess.run([str(found)], capture_output=True).returncode == 0


@pytest.mark.parametrize("lays, says", [
    ("placeholder", "The installed Claude Code program does not run on this computer: "
                    "[Errno 8] Exec format error"),
    ("nothing", "The download brought no Claude Code program for this computer"),
])
def test_an_install_whose_program_does_not_run_fails_at_install_and_keeps_the_old_one(
        fake_npm, tmp_path, monkeypatch, lays, says):
    from desktop import agent_login
    prefix = _launcher_prefix(tmp_path, monkeypatch)
    (prefix / "node_modules").mkdir(parents=True)
    (prefix / "package.json").write_text('{"dependencies": {"@anthropic-ai/claude-code": "^2.1.200"}}')
    monkeypatch.setenv("FAKE_NPM_LAYS", lays)
    ok, msg = agent_login.install_pinned(fake_npm.path, prefix, "claude-code")
    assert not ok and msg.startswith(says)
    assert (prefix / "package.json").read_text().count("^2.1.200") == 1       # the old one stays
    assert sorted(p.name for p in prefix.parent.iterdir()) == ["claude-prefix"]


def test_the_launcher_never_runs_the_placeholder_an_earlier_install_left(tmp_path, monkeypatch):
    """A prefix laid before 2026-12-15 whose postinstall did not run: its
    platform package, when it came, is the program; without one there is no
    Claude Code here — never the placeholder."""
    from desktop import agent_login, utils
    prefix = _launcher_prefix(tmp_path, monkeypatch)
    placeholder = prefix / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
    placeholder.parent.mkdir(parents=True)
    placeholder.write_text('echo "Error: claude native binary not installed." >&2\nexit 1\n')
    placeholder.chmod(0o755)
    assert utils.get_claude_executable() is None
    os_name, cpu = agent_login.npm_platform()
    program = prefix / "node_modules" / "@anthropic-ai" / f"claude-code-{os_name}-{cpu}" / "claude"
    program.parent.mkdir(parents=True)
    program.write_text(f"#!{sys.executable}\nprint('2.1.332')\n")
    program.chmod(0o755)
    assert utils.get_claude_executable() == program


def test_an_install_whose_program_the_system_ends_at_its_start_fails_at_install(
        fake_npm, tmp_path, monkeypatch):
    """A build this processor cannot run starts and is ended by a signal
    (SIGILL: an x64 build that needs AVX, under Rosetta). The signal is
    the answer's here, not a real one: a crash's core would be captured."""
    from desktop import agent_login
    prefix = _launcher_prefix(tmp_path, monkeypatch)
    run = subprocess.run

    def ended(cmd, **kwargs):
        if cmd[1:] == ["--version"]:
            return subprocess.CompletedProcess(cmd, -signal.SIGILL, stdout="", stderr="")
        return run(cmd, **kwargs)

    monkeypatch.setattr(agent_login.subprocess, "run", ended)
    ok, msg = agent_login.install_pinned(fake_npm.path, prefix, "claude-code")
    assert (ok, msg) == (False, "The installed Claude Code program was ended by the system: Illegal instruction")
    assert not prefix.exists()


@pytest.mark.parametrize("system, machine, translated, expected", [
    ("darwin", "arm64", None, ("darwin", "arm64")),
    ("darwin", "x86_64", "1", ("darwin", "arm64")),     # a Python under Rosetta on Apple silicon
    ("darwin", "x86_64", "0", ("darwin", "x64")),       # an Intel Mac
    ("darwin", "x86_64", "", ("darwin", "x64")),        # a macOS without the key
    ("win32", "AMD64", None, ("win32", "x64")),
    ("win32", "ARM64", None, ("win32", "arm64")),
    ("linux", "aarch64", None, ("linux", "arm64")),
    ("linux", "x86_64", None, ("linux", "x64")),
])
def test_the_install_names_the_machine_s_own_processor(monkeypatch, system, machine, translated, expected):
    """B-462's third road: an x64 interpreter under Rosetta reads x86_64 on
    Apple silicon, and Claude Code's x64 build does not run there."""
    from desktop import agent_login
    asked = []

    def run(cmd, **kwargs):
        asked.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=f"{translated}\n", stderr="")

    monkeypatch.setattr(agent_login.sys, "platform", system)
    monkeypatch.setattr(agent_login.platform, "machine", lambda: machine)
    monkeypatch.setattr(agent_login.subprocess, "run", run)
    agent_login.npm_platform.cache_clear()
    try:
        assert agent_login.npm_platform() == expected
    finally:
        agent_login.npm_platform.cache_clear()
    assert asked == ([] if translated is None else [["/usr/sbin/sysctl", "-n", "sysctl.proc_translated"]])


def test_only_a_windows_cmd_or_bat_runs_in_a_job(monkeypatch):
    """B-455: the Job object is for a shim, whose CLI is a grandchild; the
    CLI's own binary is ended alone (a browser it starts cold is in its job)."""
    from desktop import agent_login
    monkeypatch.setattr(agent_login.sys, "platform", "win32")
    assert agent_login._is_shim([r"C:\Users\someone\AppData\Roaming\npm\claude.cmd", "auth", "login"])
    assert agent_login._is_shim(["codex.BAT", "login"])
    assert not agent_login._is_shim([r"C:\prefix\node_modules\@anthropic-ai\claude-code-win32-x64\claude.exe"])
    assert not agent_login._is_shim(["codex"])
    monkeypatch.setattr(agent_login.sys, "platform", "darwin")
    assert not agent_login._is_shim(["claude.cmd"])


def _agents_to_pin():
    """desktop/launcher.py's _agents_to_pin, read out of its source:
    customtkinter is not in the suite's image (as
    tests/test_identity_missing_db.py reads the launcher's methods)."""
    import ast
    import logging
    import textwrap
    source = (Path(__file__).resolve().parent.parent / "desktop" / "launcher.py").read_text(encoding="utf-8")
    [cls] = [n for n in ast.parse(source).body if isinstance(n, ast.ClassDef) and n.name == "LauncherApp"]
    [method] = [f for f in cls.body if isinstance(f, ast.FunctionDef) and f.name == "_agents_to_pin"]
    ns = {"logger": logging.getLogger("launcher")}
    exec(textwrap.dedent(ast.get_source_segment(source, method)), ns)
    return lambda: ns["_agents_to_pin"](None, lambda message: None)


def test_a_start_installs_again_a_prefix_at_the_pin_without_this_machine_s_program(tmp_path, monkeypatch):
    from desktop import agent_login, utils
    prefix = _launcher_prefix(tmp_path, monkeypatch)
    (prefix / "node_modules" / "@anthropic-ai" / "claude-code" / "bin").mkdir(parents=True)
    for f in agent_login.PINNED_FILES:
        shutil.copyfile(agent_login.AGENT_TREES / "claude-code" / f, prefix / f)
    assert agent_login.at_pin(prefix, "claude-code")
    installed = []
    monkeypatch.setattr(utils, "install_claude_runtime", lambda: installed.append("claude-code") or (True, ""))
    monkeypatch.setattr(utils, "install_codex_runtime", lambda: installed.append("codex") or (True, ""))
    start = _agents_to_pin()
    start()
    assert installed == ["claude-code"]                   # Codex was never installed here

    os_name, cpu = agent_login.npm_platform()
    program = prefix / "node_modules" / "@anthropic-ai" / f"claude-code-{os_name}-{cpu}" / "claude"
    program.parent.mkdir(parents=True)
    program.write_text("#!/bin/sh\n")
    start()
    assert installed == ["claude-code"]


def _checked_in_a_thread():
    """checked() on a thread of its own: a check that waited on a file would
    leave it alive (the assertion's bound, not a pause)."""
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("exe", agent_install.checked()), daemon=True)
    t.start()
    t.join(30)
    assert not t.is_alive(), "the check waited on what it opened"
    return out["exe"]


@pytest.mark.parametrize("which", ["tarball", "binary"])
def test_a_fifo_in_a_file_s_place_is_refused_never_waited_on(node, npm, which):
    node.pin("2.1.316")
    node.install()
    folder = node.folder("2.1.316")
    target = next((folder / "release").iterdir()) if which == "tarball" else folder / "claude"
    target.unlink()
    os.mkfifo(target)
    agent_install._checked = None                   # a new process
    ended = node.ended()
    assert _checked_in_a_thread() is None
    assert ended.wait(30)
    assert len(npm.asked) == 2
    assert agent_install.checked() == folder / "claude"


def test_a_copy_missing_its_release_is_fetched_again_not_left_unrunnable(node, npm):
    node.pin("2.1.316")
    node.install()
    shutil.rmtree(node.folder("2.1.316") / "release")
    agent_install._checked = None
    ended = node.ended()
    assert agent_install.checked() is None
    assert ended.wait(30)
    assert agent_install.checked() == node.folder("2.1.316") / "claude"


def test_a_cache_folder_made_a_link_is_replaced_once_not_fetched_on_every_check(node, npm, tmp_path):
    node.pin("2.1.316")
    node.install()
    elsewhere = tmp_path / "elsewhere"
    agent_install.root().rename(elsewhere)
    agent_install.root().symlink_to(elsewhere)
    agent_install._checked = None
    ended = node.ended()
    assert agent_install.checked() is None
    assert ended.wait(30)
    assert not agent_install.root().is_symlink()
    assert agent_install.checked() == node.folder("2.1.316") / "claude"
    assert agent_install.checked() == node.folder("2.1.316") / "claude"
    assert len(npm.asked) == 2
    assert (elsewhere / f"2.1.316-{ARCH}" / "claude").read_bytes() == _binary("2.1.316")   # never touched


def test_a_swap_a_held_file_refuses_puts_the_installed_cli_back(tmp_path, monkeypatch):
    from desktop import agent_login
    npm = tmp_path / "npm"
    npm.write_text("#!" + sys.executable + "\n" + FAKE_NPM, encoding="utf-8")
    npm.chmod(0o755)
    monkeypatch.setenv("FAKE_NPM_LOG", str(tmp_path / "npm.log"))
    prefix = tmp_path / "claude-prefix"
    (prefix / "node_modules").mkdir(parents=True)
    (prefix / "package.json").write_text('{"dependencies": {"@anthropic-ai/claude-code": "^2.1.200"}}')
    rename = Path.rename

    def held(self, target):
        if self.name.endswith(".next"):
            raise PermissionError(32, "The process cannot access the file", str(self))
        return rename(self, target)

    monkeypatch.setattr(Path, "rename", held)
    ok, msg = agent_login.install_pinned(npm, prefix, "claude-code")
    assert not ok and "could not take the installed one's place" in msg
    assert (prefix / "package.json").read_text().count("^2.1.200") == 1
    assert (prefix / "node_modules").is_dir()
    assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith("claude-prefix")) == ["claude-prefix"]


def test_the_launcher_s_cli_checks_run_with_the_updates_shut(tmp_path, monkeypatch):
    from desktop import agent_login, utils
    envs = []

    def run(cmd, **kwargs):
        envs.append(kwargs["env"])
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

    monkeypatch.setattr(utils.subprocess, "run", run)
    monkeypatch.setattr(utils, "get_claude_executable", lambda: tmp_path / "claude")
    monkeypatch.setattr(utils, "get_codex_executable", lambda: tmp_path / "codex")
    utils.claude_authenticated()
    utils.claude_auth_verified(timeout=1)
    utils.codex_authenticated()
    utils.codex_auth_verified(timeout=1)
    assert len(envs) == 4
    for env in envs:
        assert {k: env.get(k) for k in agent_login.UPDATES_SHUT} == agent_login.UPDATES_SHUT


def test_a_fifo_at_the_failed_record_is_no_record_and_never_waited_on(node, tmp_path):
    node.pin("2.1.316", integrity_of=b"what the release signed")
    agent_install.root().mkdir(parents=True)
    os.mkfifo(agent_install._failed_path())
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("lately", agent_install._refused_lately("2.1.316")),
                         daemon=True)
    t.start()
    t.join(30)
    assert not t.is_alive() and out["lately"] is False
    s = node.install(asked=False)                   # a start: refused, its record not written into the fifo
    assert s["error"]["kind"] == "refused"
    assert not agent_install._refused_lately("2.1.316")


@pytest.mark.parametrize("in_docker, signed_in", [(True, False), (False, True)])
def test_an_api_key_helper_of_the_node_s_own_settings_signs_in_no_docker_turn(monkeypatch, tmp_path,
                                                                             in_docker, signed_in):
    monkeypatch.setattr(claude_code, "claude_to_run", lambda: tmp_path / "claude")
    monkeypatch.setattr(claude_code_runner, "IN_DOCKER", in_docker)
    monkeypatch.setattr(claude_code_runner, "spawn_kwargs", lambda env: {"env": env})
    said = json.dumps({"loggedIn": True, "authMethod": "api_key_helper", "apiProvider": "firstParty"})
    monkeypatch.setattr(claude_code.subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=said, stderr=""))
    assert claude_code._cli_status()["signed_in"] is signed_in
