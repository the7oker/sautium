"""The headless CLI sign-in driver (desktop/agent_login.py): what it reads
off the two CLIs' output, and how it runs a process — against a stand-in
script that replays the real CLIs' lines (captured 2026-09-09 from
claude-code 2.1.266 and codex-cli 0.149). The real OAuth flows are verified
by hand on the launcher and the Docker node."""

import ctypes
import math
import os
import subprocess
import sys
import textwrap
import threading
import time

import psutil
import pytest

from desktop import agent_login
from desktop.agent_login import AgentLogin

CLAUDE_URL = (
    "https://claude.com/cai/oauth/authorize?code=true&client_id=9d1c250a-e61b-44d9-88ed-5944d1962f5e"
    "&response_type=code&redirect_uri=https%3A%2F%2Fplatform.claude.com%2Foauth%2Fcode%2Fcallback"
    "&scope=user%3Ainference&code_challenge=qwRz0Ch38gi0Dv&code_challenge_method=S256&state=G0PZtzu2"
)
CLAUDE_OUTPUT = (
    "Opening browser to sign in…\n"
    f"If the browser didn't open, visit: {CLAUDE_URL}\n"
    "Paste code here if prompted > "
)
CODEX_DEVICE_OUTPUT = textwrap.dedent("""\
    Welcome to Codex [v0.149.0]
    OpenAI's command-line coding agent
    Follow these steps to sign in with ChatGPT using device code authorization:
    1. Open this link in your browser and sign in to your account
       https://auth.openai.com/codex/device
    2. Enter this one-time code (expires in 15 minutes)
       3S7N-O960X
    Continue only if you started this login in Codex. If a website or another person gave you this code, cancel.
""")
CODEX_BROWSER_OUTPUT = textwrap.dedent("""\
    Starting local login server on http://localhost:1455.
    If your browser did not open, navigate to this URL to authenticate:
    https://auth.openai.com/oauth/authorize?response_type=code&client_id=app_EMoamEEZ73f0CkXaXp7hrann&redirect_uri=http%3A%2F%2Flocalhost%3A1455%2Fauth%2Fcallback&state=ajkVh2H5
    On a remote or headless machine? Use `codex login --device-auth` instead.
""")


def test_parse_claude_link_and_prompt():
    parsed = agent_login.parse_output("claude", CLAUDE_OUTPUT)
    assert parsed == {"url": CLAUDE_URL, "code": None, "accepts_code": True}


def test_parse_claude_before_the_prompt_arrives():
    head = CLAUDE_OUTPUT.split("Paste")[0]
    parsed = agent_login.parse_output("claude", head)
    assert parsed["url"] == CLAUDE_URL
    assert parsed["accepts_code"] is False


def test_parse_codex_device_flow():
    parsed = agent_login.parse_output("codex", CODEX_DEVICE_OUTPUT)
    assert parsed == {"url": "https://auth.openai.com/codex/device",
                      "code": "3S7N-O960X", "accepts_code": False}


def test_parse_codex_device_flow_coloured_into_a_pipe():
    # codex 0.153 inside the Docker image, captured through the driver.
    text = ("\nWelcome to Codex [v\x1b[90m0.153.4\x1b[0m]\n"
            "1. Open this link in your browser and sign in to your account\n"
            "   \x1b[94mhttps://auth.openai.com/codex/device\x1b[0m\n\n"
            "2. Enter this one-time code \x1b[90m(expires in 15 minutes)\x1b[0m\n"
            "   \x1b[94m3TUR-VBOJ9\x1b[0m\n\n")
    parsed = agent_login.parse_output("codex", text)
    assert parsed == {"url": "https://auth.openai.com/codex/device",
                      "code": "3TUR-VBOJ9", "accepts_code": False}


def test_parse_codex_browser_flow_skips_the_local_server_line():
    parsed = agent_login.parse_output("codex", CODEX_BROWSER_OUTPUT)
    assert parsed["url"].startswith("https://auth.openai.com/oauth/authorize?")
    assert parsed["code"] is None
    assert parsed["accepts_code"] is False


def test_failure_message_drops_the_shared_prompt_line():
    text = CLAUDE_OUTPUT + "Login failed: Request failed with status code 400\n"
    assert agent_login.failure_message(text) == "Login failed: Request failed with status code 400"
    assert agent_login.failure_message("") == "The sign-in process exited without a message."


def test_login_commands():
    assert agent_login.claude_login_command("/x/claude") == ["/x/claude", "auth", "login"]
    assert agent_login.codex_login_command("/x/codex", device=False) == ["/x/codex", "login"]
    assert agent_login.codex_login_command("/x/codex", device=True) == ["/x/codex", "login", "--device-auth"]


# --- the driver against a stand-in CLI -------------------------------------

FAKE_CLI = textwrap.dedent("""\
    import os, sys, time
    mode = sys.argv[1]
    if mode == "store-then-hang":
        # Killed between storing its credential and its exit
        with open(os.environ["FAKE_STORE"], "w") as f:
            f.write("{}")
        mode = "codex-device"
    if mode == "cli-of-a-shim":
        with open(os.environ["FAKE_PID_FILE"], "w") as f:
            f.write(str(os.getpid()))
        mode = "codex-device"
    if mode == "claude":
        sys.stdout.write("Opening browser to sign in…\\n")
        sys.stdout.write("If the browser didn't open, visit: https://claude.com/cai/oauth/authorize?code=true&state=x\\n")
        sys.stdout.write("Paste code here if prompted > ")
        sys.stdout.flush()
        code = sys.stdin.readline().strip()
        if code == "good#code":
            sys.stdout.write("Login successful\\n")
            sys.exit(0)
        sys.stdout.write("Login failed: Request failed with status code 400\\n")
        sys.exit(1)
    if mode == "claude-again":
        for _ in range(2):
            sys.stdout.write("Paste code here if prompted > ")
            sys.stdout.flush()
            if sys.stdin.readline().strip() == "good#code":
                sys.stdout.write("Login successful\\n")
                sys.exit(0)
            sys.stdout.write("Invalid code\\n")
        sys.exit(1)
    if mode == "claude-deaf":
        sys.stdout.write("Paste code here if prompted > ")
        sys.stdout.flush()
        time.sleep(60)
    if mode == "codex-device":
        sys.stdout.write("1. Open this link in your browser and sign in to your account\\n")
        sys.stdout.write("   https://auth.openai.com/codex/device\\n")
        sys.stdout.write("2. Enter this one-time code (expires in 15 minutes)\\n")
        sys.stdout.write("   3S7N-O960X\\n")
        sys.stdout.flush()
        time.sleep(60)
        sys.exit(0)
    if mode == "hang":
        time.sleep(60)
""")


@pytest.fixture
def fake_cli(tmp_path):
    script = tmp_path / "fake_cli.py"
    script.write_text(FAKE_CLI, encoding="utf-8")
    return [sys.executable, "-u", str(script)]


class Changes:
    """Collects on_change snapshots and lets a test wait for a state."""

    def __init__(self):
        self.snaps = []
        self._cv = threading.Condition()

    def __call__(self, snap):
        with self._cv:
            self.snaps.append(snap)
            self._cv.notify_all()

    def wait_for(self, pred, timeout=10.0):
        deadline = time.monotonic() + timeout
        with self._cv:
            while True:
                for snap in self.snaps:
                    if pred(snap):
                        return snap
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AssertionError(f"no snapshot matched; got {self.snaps}")
                self._cv.wait(remaining)


def test_claude_flow_accepts_a_pasted_code(fake_cli):
    changes = Changes()
    login = AgentLogin("claude", fake_cli + ["claude"], {}, on_change=changes)
    snap = login.start()
    assert snap["running"] and snap["url"] is None
    ready = changes.wait_for(lambda s: s["accepts_code"])
    assert ready["url"] == "https://claude.com/cai/oauth/authorize?code=true&state=x"
    assert not ready["code_sent"]
    login.take_code(" good#code \n")()
    done = changes.wait_for(lambda s: not s["running"])
    assert done["exit_code"] == 0 and done["error"] is None and not done["cancelled"]
    # Ended by the pasted code, not a browser callback: the screen says which.
    assert done["completed"] and done["code_sent"]
    assert login.snapshot()["accepts_code"] is False


def test_pipes_stay_binary_under_a_text_mode_spawn_setup(fake_cli):
    # The assistant runners' spawn kwargs carry text=True (their chat
    # turns); the driver must still get a byte stream with read1.
    changes = Changes()
    login = AgentLogin("claude", fake_cli + ["claude"],
                       {"text": True, "encoding": "utf-8", "errors": "replace"},
                       on_change=changes)
    login.start()
    changes.wait_for(lambda s: s["accepts_code"])
    login.take_code("good#code")()
    done = changes.wait_for(lambda s: not s["running"])
    assert done["exit_code"] == 0 and done["error"] is None


def test_claude_flow_reports_a_rejected_code(fake_cli):
    changes = Changes()
    login = AgentLogin("claude", fake_cli + ["claude"], {}, on_change=changes)
    login.start()
    changes.wait_for(lambda s: s["accepts_code"])
    login.take_code("bogus")()
    done = changes.wait_for(lambda s: not s["running"])
    assert done["exit_code"] == 1
    assert done["error"] == "Login failed: Request failed with status code 400"
    with pytest.raises(RuntimeError):
        login.take_code("late")


def test_a_second_code_waits_for_the_prompt_after_the_first(fake_cli):
    """The pipe holds at most one code the CLI has not read: a CLI that
    stopped reading is handed no second (on Windows a pipe blocks its writer
    past a few KB), and a CLI that asks again takes the next."""
    changes = Changes()
    login = AgentLogin("claude", fake_cli + ["claude-deaf"], {}, on_change=changes)
    login.start()
    changes.wait_for(lambda s: s["accepts_code"])
    login.take_code("first")()
    assert login.snapshot()["code_sent"] and not login.snapshot()["accepts_code"]
    with pytest.raises(RuntimeError, match="does not take a pasted code"):
        login.take_code("second")
    login.cancel()
    assert changes.wait_for(lambda s: not s["running"])["cancelled"]

    changes = Changes()
    login = AgentLogin("claude", fake_cli + ["claude-again"], {}, on_change=changes)
    login.start()
    changes.wait_for(lambda s: s["accepts_code"])
    login.take_code("bogus")()
    changes.wait_for(lambda s: s["accepts_code"] and s["code_sent"])     # asked again
    login.take_code("good#code")()
    done = changes.wait_for(lambda s: not s["running"])
    assert done["exit_code"] == 0 and done["completed"]


def test_a_code_needs_a_running_prompt(fake_cli):
    login = AgentLogin("codex", fake_cli + ["codex-device"], {}, flow="device")
    with pytest.raises(RuntimeError):
        login.take_code("x")
    changes = Changes()
    login = AgentLogin("codex", fake_cli + ["codex-device"], {}, on_change=changes, flow="device")
    login.start()
    seen = changes.wait_for(lambda s: s["code"] is not None)
    assert seen["url"] == "https://auth.openai.com/codex/device"
    assert seen["code"] == "3S7N-O960X"
    with pytest.raises(RuntimeError):
        login.take_code("x")
    with pytest.raises(ValueError):
        login.take_code("   ")
    login.cancel()
    done = changes.wait_for(lambda s: not s["running"])
    assert done["cancelled"] and done["error"] is None


def test_start_is_idempotent_while_running_and_restarts_after(fake_cli):
    changes = Changes()
    login = AgentLogin("codex", fake_cli + ["hang"], {}, on_change=changes)
    first = login.start()
    again = login.start()
    assert first["started_at"] == again["started_at"] and again["running"]
    login.cancel()
    changes.wait_for(lambda s: not s["running"])
    second = login.start()
    assert second["running"] and second["started_at"] >= first["started_at"]
    assert second["error"] is None and not second["cancelled"]
    login.cancel()
    changes.wait_for(lambda s: not s["running"] and s["started_at"] == second["started_at"])


def test_deadline_kills_and_reports_a_timeout(fake_cli):
    changes = Changes()
    login = AgentLogin("claude", fake_cli + ["hang"], {}, on_change=changes, deadline=0.5)
    login.start()
    done = changes.wait_for(lambda s: not s["running"], timeout=10.0)
    assert done["timed_out"] and "timed out" in done["error"]


# --- what a kill ends (B-455) ------------------------------------------------

def _ended(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


def _still_there(pids) -> list:
    """The processes of `pids` to wait for: one that ended before its handle
    was made is waited for already."""
    found = []
    for pid in pids:
        try:
            found.append(psutil.Process(pid))
        except psutil.NoSuchProcess:
            continue
    return found


def _shim(tmp_path, fake_cli):
    """An npm shim's shape: a script that runs the CLI as its child — a
    POSIX shell script, or on Windows a .cmd that cmd.exe runs (the Job
    object's case)."""
    if sys.platform == "win32":
        shim = tmp_path / "shim.cmd"
        shim.write_text(f'@"{sys.executable}" -u "{fake_cli[2]}" cli-of-a-shim\r\n'
                        '@echo the shim outlived its CLI\r\n')
    else:
        shim = tmp_path / "shim"
        shim.write_text(f'#!/bin/sh\n"{sys.executable}" -u "{fake_cli[2]}" cli-of-a-shim\n'
                        'echo "the shim outlived its CLI"\n')
        shim.chmod(0o755)
    return shim


def _stop(login, end):
    """The page's Cancel, or the deadline (its timer's call, made now)."""
    if end == "cancel":
        login.cancel()
    else:
        login._expire()


@pytest.mark.parametrize("end", ["cancel", "deadline"])
def test_a_kill_ends_the_cli_a_shim_started_not_the_shim_alone(fake_cli, tmp_path, monkeypatch, end):
    """Through an npm shim the CLI is the spawned process's child. Ending the
    shim alone left the CLI running, its pipe open — the run never ended,
    and the CLI could finish a sign-in the page said was over. On Windows
    this runs the Job object (run on a Windows host for AGENT-CLI-1; the
    lab is Linux)."""
    shim = _shim(tmp_path, fake_cli)
    pid_file = tmp_path / "cli.pid"
    monkeypatch.setenv("FAKE_PID_FILE", str(pid_file))
    changes = Changes()
    login = AgentLogin("codex", [str(shim)], {}, on_change=changes, flow="device")
    login.start()
    changes.wait_for(lambda s: s["code"] is not None)
    cli = int(pid_file.read_text())
    _stop(login, end)
    done = changes.wait_for(lambda s: not s["running"], timeout=10.0)
    # The run ends at the end of the CLI's pipe, which the kernel closes a
    # moment before the process itself is over
    psutil.wait_procs(_still_there([cli]), timeout=10)
    assert _ended(cli)
    assert (done["cancelled"], done["timed_out"]) == (end == "cancel", end == "deadline")
    assert not done["completed"]


# A CLI's shape as codex's is: its server in a process group of its own, and
# a process that server started, all of them deaf to the end of their input
_CLI_OF_GROUPS = """
import os, subprocess, sys, time
if len(sys.argv) < 3:
    subprocess.Popen([sys.executable, __file__, *sys.argv[1:], "below"], process_group=0)
print(os.getpid(), flush=True)
time.sleep(60)
"""


@pytest.fixture
def cli_of_groups(tmp_path):
    """spawn_whole's process of that shape and the pids of all three."""
    script = tmp_path / "cli.py"
    script.write_text(_CLI_OF_GROUPS)
    proc, job = agent_login.spawn_whole([sys.executable, str(script)],
                                        {"stdout": subprocess.PIPE, "text": True}, in_job=False)
    pids = [int(proc.stdout.readline()) for _ in range(3)]
    yield proc, pids
    for pid in pids:
        if not _ended(pid):
            os.kill(pid, 9)
    proc.wait()
    proc.stdout.close()


@pytest.mark.skipif(sys.platform == "win32", reason="a session is POSIX's; on Windows a job holds all of it")
def test_a_kill_ends_what_the_cli_put_in_process_groups_of_its_own(cli_of_groups):
    """codex puts each MCP server in a group of its own. The kill of its own
    group alone left there a server that did not leave by itself, at work
    after a sign-out (measured on 0.174 and 0.178)."""
    proc, pids = cli_of_groups
    assert len({os.getpgid(pid) for pid in pids}) > 1
    beside = agent_login.end_whole(proc, None)
    assert sorted(beside) == sorted(set(pids) - {proc.pid})
    proc.wait()
    psutil.wait_procs(_still_there(beside), timeout=10)
    assert all(_ended(pid) for pid in pids)
    with pytest.raises(ProcessLookupError):
        agent_login.end_whole(proc, None)


@pytest.fixture
def first_process(monkeypatch):
    """This process as a container's first one: a dead process's children
    fall to it (PR_SET_CHILD_SUBREAPER)."""
    prctl = ctypes.CDLL(None, use_errno=True).prctl
    assert prctl(36, 1, 0, 0, 0) == 0
    monkeypatch.setattr(agent_login.os, "getpid", lambda: 1)
    yield
    prctl(36, 0, 0, 0, 0)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="a subreaper is Linux's")
def test_a_containers_first_process_keeps_no_zombie_of_what_it_ended(cli_of_groups, first_process):
    """The node's process is its container's first: what the killed CLI had
    started falls to it, and stayed a zombie until the container's restart."""
    proc, pids = cli_of_groups
    beside = agent_login.end_whole(proc, None)
    proc.wait()
    agent_login.reap(beside)
    assert not [pid for pid in pids if psutil.pid_exists(pid)]


def _store_look(store):
    """A store as `stored` reads one: a credential written since the run began."""
    return lambda started_at: store.exists() and store.stat().st_mtime >= math.floor(started_at)


@pytest.mark.parametrize("end", ["cancel", "deadline"])
def test_a_run_stopped_after_its_cli_stored_the_sign_in_ends_as_one(fake_cli, tmp_path, monkeypatch, end):
    """A kill that came after the CLI stored its credential (B-455): the run
    signed the agent in, and its end says so as a completion does — stopped
    too, so the page can say both."""
    store = tmp_path / "auth.json"
    monkeypatch.setenv("FAKE_STORE", str(store))
    changes = Changes()
    login = AgentLogin("codex", fake_cli + ["store-then-hang"], {}, on_change=changes, flow="device",
                       stored=_store_look(store))
    login.start()
    changes.wait_for(lambda s: s["code"] is not None)
    _stop(login, end)
    done = changes.wait_for(lambda s: not s["running"], timeout=10.0)
    assert done["completed"] and done["error"] is None and done["exit_code"] != 0
    assert (done["cancelled"], done["timed_out"]) == (end == "cancel", end == "deadline")


def test_a_run_stopped_before_its_cli_stored_anything_is_no_sign_in(fake_cli, tmp_path):
    store = tmp_path / "auth.json"
    changes = Changes()
    login = AgentLogin("codex", fake_cli + ["codex-device"], {}, on_change=changes, flow="device",
                       stored=_store_look(store))
    login.start()
    changes.wait_for(lambda s: s["code"] is not None)
    login.cancel()
    done = changes.wait_for(lambda s: not s["running"])
    assert done["cancelled"] and not done["completed"] and done["error"] is None


def test_a_store_that_cannot_be_read_after_the_kill_still_ends_the_run(fake_cli, caplog):
    def unreadable(started_at):
        raise PermissionError(13, "Permission denied")
    changes = Changes()
    login = AgentLogin("codex", fake_cli + ["codex-device"], {}, on_change=changes, flow="device",
                       stored=unreadable)
    login.start()
    changes.wait_for(lambda s: s["code"] is not None)
    login.cancel()
    done = changes.wait_for(lambda s: not s["running"])
    assert done["cancelled"] and not done["completed"]
    assert "the store could not be read after the kill" in caplog.text


def test_a_cli_that_exits_by_itself_is_never_looked_at_again(fake_cli):
    looks = []
    changes = Changes()
    login = AgentLogin("claude", fake_cli + ["claude"], {}, on_change=changes,
                       stored=lambda started_at: looks.append(started_at) or True)
    login.start()
    changes.wait_for(lambda s: s["accepts_code"])
    login.take_code("bogus")()
    done = changes.wait_for(lambda s: not s["running"])
    assert done["exit_code"] == 1 and not done["completed"] and looks == []


def test_a_stop_after_the_cli_exited_changes_nothing_its_end_reads(fake_cli):
    """The store's look after a kill takes seconds (a status command): a
    deadline or a sign-out landing then has no process to end and must not
    turn a cancelled run into a timed-out one, and a code pasted then has
    no CLI to read it."""
    looking, go_on = threading.Event(), threading.Event()

    def slow_look(started_at):
        looking.set()
        assert go_on.wait(10)
        return False

    changes = Changes()
    login = AgentLogin("claude", fake_cli + ["claude-deaf"], {}, on_change=changes, stored=slow_look)
    login.start()
    changes.wait_for(lambda s: s["accepts_code"])
    login.cancel()
    assert looking.wait(10)
    assert not changes.wait_for(lambda s: s["running"] and s["cancelled"])["accepts_code"]   # said at once
    login._expire()
    login.cancel(by="sign_out")
    assert not login.snapshot()["accepts_code"]
    with pytest.raises(RuntimeError, match="No sign-in is in progress"):
        login.take_code("late#code")
    go_on.set()
    done = changes.wait_for(lambda s: not s["running"])
    assert done["cancelled"] and done["cancelled_by"] is None
    assert not done["timed_out"] and done["error"] is None and not done["code_sent"]


def test_a_shim_the_job_cannot_hold_is_ended_not_left_suspended(fake_cli, monkeypatch):
    """Windows starts a shim suspended and resumes it once a Job object
    holds it; a job that cannot be made or cannot hold it leaves a process
    that ends only by a kill — start() kills it and says why, never waiting
    on it forever (under the lock every snapshot takes). The suspension and
    the job are Windows'; the order is checked here on any system."""
    spawned = []

    class Recorded(agent_login.subprocess.Popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            spawned.append(self)

    def refused(pid):
        raise PermissionError(5, "Access is denied")

    monkeypatch.setattr(agent_login, "_is_shim", lambda cmd: True)
    monkeypatch.setattr(agent_login, "_CREATE_SUSPENDED", 0)
    monkeypatch.setattr(agent_login, "_windows_job", refused)
    monkeypatch.setattr(agent_login.subprocess, "Popen", Recorded)
    login = AgentLogin("codex", fake_cli + ["hang"], {}, flow="device")
    began = time.monotonic()
    with pytest.raises(PermissionError):
        login.start()
    assert time.monotonic() - began < 10                  # killed, not waited out (60 s)
    [proc] = spawned
    assert proc.returncode is not None and proc.stdin.closed and proc.stdout.closed
    assert not login.snapshot()["running"]
