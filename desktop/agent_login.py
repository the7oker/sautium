"""One sign-in driver for both CLI agents — Claude Code and OpenAI Codex.

Neither CLI needs a terminal to sign in; the console window Sautium used to
open for `/login` and `codex login` was the only interactive thing about
either flow. Measured on claude-code 2.1.266 and codex-cli 0.149 (2026-09-09):

- `claude auth login` writes two lines and waits: "Opening browser to sign
  in…" and "If the browser didn't open, visit: <URL>", then the prompt
  "Paste code here if prompted >" (no newline). The URL it PRINTS carries
  `redirect_uri=https://platform.claude.com/oauth/code/callback` — a page
  that shows the user a code to paste. The URL it hands to the BROWSER is
  the same request with `redirect_uri=http://localhost:<random>/callback`,
  so on the machine running the CLI the click on Authorize completes the
  login by itself; the printed URL and the pasted code are for a browser
  on another machine (a phone, Docker's host). The code is read from a
  stdin pipe; a wrong one exits 1 with "Login failed: …". Success prints
  "Login successful", exits 0 and stores the credentials where the chat
  turns read them (~/.claude/.credentials.json, or the macOS Keychain).
- `codex login` starts its callback server on the FIXED port 1455, prints
  the auth URL, opens the browser itself and exits 0 with auth.json
  written once the callback lands. `codex login --device-auth` prints
  `https://auth.openai.com/codex/device` plus a one-time code (15 min) and
  polls OpenAI itself — the flow for a browser that cannot reach the
  CLI's localhost (Docker, a phone). Neither reads stdin.

The driver is one process per agent, read on a thread, with a snapshot the
launcher wizard renders directly and the backend serves over
/api/settings/ai/<agent>/state; `on_change` fires from the reader thread on
every parsed change and on exit, which is what wakes the SSE clients — the
2-second credential polls both surfaces used to run are gone.

Also here, as both surfaces' one copy: every spawn's updates shut
(`UPDATES_SHUT`), the launcher's install of a CLI at the release's pin
(`install_pinned`, B-174 point 2) — `npm ci` of the tree's own package.json
and lockfile, the version and hashes the signed release names, never "the
newest at install" — and where that install's program is (`native_binary`).

The program a launcher runs is the platform package's own binary, which the
install lays with no script of the vendor's (since 2026-12-15, AGENT-CLI-1,
B-462). Claude Code's main package ships `bin/claude.exe` as a 500-byte
shell text with no `#!`, which its postinstall replaces with the platform
binary — and every way that script does not (the person's npm config with
`ignore-scripts` or `omit=optional`, an x64 Node under Rosetta 2, a platform
package that did not download) leaves the placeholder with `npm ci` exiting
0: the Mac launcher said "installed", and the first spawn failed with
"[Errno 8] Exec format error". So the install names the platform itself,
keeps the vendor's scripts out, and runs the program it laid (`--version`)
before it takes the installed one's place.
"""

from __future__ import annotations

import codecs
import functools
import logging
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, List, Optional, Tuple

import psutil

logger = logging.getLogger(__name__)

# Codex device codes expire after 15 minutes; `claude auth login` would
# wait forever, and a browser tab the user closed must not keep a process
# and a callback port alive behind the settings screen.
DEADLINE_SECONDS = 15 * 60

_URL_RE = re.compile(r"https://\S+")
_DEVICE_CODE_RE = re.compile(r"^\s*([A-Z0-9]{3,8}-[A-Z0-9]{3,8})\s*$", re.MULTILINE)
_CLAUDE_CODE_PROMPT = "Paste code here"
# codex 0.153 colours its output even into a pipe (`\x1b[94m<url>\x1b[0m`);
# claude renders plain text without a TTY. Parsing sees neither.
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")


def claude_login_command(exe) -> list:
    return [str(exe), "auth", "login"]


def codex_login_command(exe, device: bool) -> list:
    cmd = [str(exe), "login"]
    if device:
        cmd.append("--device-auth")
    return cmd


# Every update path of an agent CLI shut, Claude Code's `claude update`
# included (DISABLE_UPDATES; DISABLE_AUTOUPDATER alone leaves it): a CLI runs
# as the version the release pins, never one it fetched itself. Set on every
# spawn of either CLI — here and in the backend's spawn_kwargs.
UPDATES_SHUT = {"DISABLE_AUTOUPDATER": "1", "DISABLE_UPDATES": "1"}

# Claude Code's own usage metrics and error reports, which it sends its vendor
# by default (code.claude.com/docs/en/data-usage, read 2026-12-23): off in every
# spawn of the node's. Any value turns each off, "0" too. The first also stops
# its feature flags and its "How is Claude doing?" survey; nothing the node
# asks of it is behind a flag. Codex's have a flag of their own (codex_runner).
REPORTS_SHUT = {"DISABLE_TELEMETRY": "1", "DISABLE_ERROR_REPORTING": "1"}

# Claude Code asks claude.ai for the skills of the account it is signed in to
# in every session (`-p`) that reads the person's own settings (measured on
# 2.1.351; 2.1.332 did not). The node's assistant takes no skill and no plugin
# of the person's: off, for the call alone, in each session a launcher node
# starts. A Docker node's session, with the project's settings alone
# (claude_code_runner._settings_flags), asks for no list, nor do `auth`,
# `--version` and `--help` (measured).
ACCOUNT_SYNC_OFF = ("--settings", '{"syncClaudeAiSkills": false, "syncClaudeAiPlugins": false}')

# What an agent CLI inherits of this process's environment, by name in any
# case: where the system keeps things and how it opens a browser, a proxy,
# certificates, the person's no to tracking. Everything else stays here —
# a provider plugin reads its credential from the environment
# (backend/streaming/loader.py) under a name no list of secrets can know.
# The MCP servers a CLI starts are configured whole (config_manager.
# mcp_servers) and need none of it either.
_AGENT_ENV = frozenset("""
    PATH HOME USER LOGNAME SHELL TERM LANG LANGUAGE TZ TMPDIR TMP TEMP
    BROWSER DISPLAY WAYLAND_DISPLAY XAUTHORITY DBUS_SESSION_BUS_ADDRESS __CF_USER_TEXT_ENCODING
    SYSTEMROOT SYSTEMDRIVE WINDIR COMSPEC PATHEXT OS USERNAME USERDOMAIN USERPROFILE HOMEDRIVE HOMEPATH
    APPDATA LOCALAPPDATA PROGRAMDATA ALLUSERSPROFILE PUBLIC COMPUTERNAME PSMODULEPATH
    PROGRAMFILES PROGRAMFILES(X86) PROGRAMW6432 COMMONPROGRAMFILES COMMONPROGRAMFILES(X86) COMMONPROGRAMW6432
    PROCESSOR_ARCHITECTURE PROCESSOR_IDENTIFIER PROCESSOR_LEVEL PROCESSOR_REVISION NUMBER_OF_PROCESSORS
    HTTP_PROXY HTTPS_PROXY ALL_PROXY NO_PROXY NODE_USE_ENV_PROXY
    SSL_CERT_FILE SSL_CERT_DIR REQUESTS_CA_BUNDLE CURL_CA_BUNDLE
    NODE_EXTRA_CA_CERTS NODE_USE_SYSTEM_CA NODE_OPTIONS NODE_TLS_REJECT_UNAUTHORIZED
    DO_NOT_TRACK
""".split())
# The CLIs' own settings (a config home, a gateway in front of the model),
# the XDG folders and the locale
_AGENT_ENV_FAMILIES = ("CLAUDE_", "ANTHROPIC_", "CODEX_", "XDG_", "LC_")
# An API key among them the CLI would bill instead of the sign-in the owner
# chose, without a word
_BILLED_KEYS = frozenset({"ANTHROPIC_API_KEY", "CODEX_API_KEY"})


def agent_env() -> dict:
    """The environment every agent CLI starts with; a caller adds its own."""
    def kept(name: str) -> bool:
        return (name in _AGENT_ENV or name.startswith(_AGENT_ENV_FAMILIES)) and name not in _BILLED_KEYS
    return {**{k: v for k, v in os.environ.items() if kept(k.upper())}, **REPORTS_SHUT}


# The release's pins: backend/agents/<cli>/{package.json, package-lock.json}
# of the launcher's own tree
AGENT_TREES = Path(__file__).resolve().parent.parent / "backend" / "agents"
PINNED_FILES = ("package.json", "package-lock.json")


def at_pin(prefix: Path, cli: str) -> bool:
    """The CLI in `prefix` was installed from this release's pin."""
    return all((prefix / f).is_file() and (prefix / f).read_bytes() == (AGENT_TREES / cli / f).read_bytes()
               for f in PINNED_FILES)


def _remove(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path)


CLI_NAMES = {"claude-code": "Claude Code", "codex": "Codex"}


@functools.lru_cache(maxsize=1)
def npm_platform() -> Tuple[str, str]:
    """npm's names (`os`, `cpu`) for this machine: the platform package an
    install lays and runs. The machine's own processor, not the
    interpreter's: a Python translated by Rosetta 2 on Apple silicon says
    x86_64, and Claude Code's x64 build does not run there (it needs AVX) —
    the vendor's own postinstall asks the same sysctl."""
    cpu = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x64"
    if sys.platform == "darwin" and cpu == "x64":
        translated = subprocess.run(["/usr/sbin/sysctl", "-n", "sysctl.proc_translated"],
                                    capture_output=True, text=True).stdout.strip()
        if translated == "1":
            cpu = "arm64"
    return {"win32": "win32", "darwin": "darwin"}.get(sys.platform, "linux"), cpu


def native_binary(node_modules: Path, cli: str) -> Optional[Path]:
    """The CLI's own program for this machine under `node_modules`, in its
    platform package: `@anthropic-ai/claude-code-<os>-<cpu>/claude[.exe]`,
    `@openai/codex-<os>-<cpu>/vendor/<triple>/bin/codex[.exe]` (the rust
    triple globbed, so a renamed target still resolves). None when that
    package is not there."""
    os_name, cpu = npm_platform()
    exe = ".exe" if os_name == "win32" else ""
    if cli == "claude-code":
        binary = node_modules / "@anthropic-ai" / f"claude-code-{os_name}-{cpu}" / f"claude{exe}"
        return binary if binary.is_file() else None
    vendor = node_modules / "@openai" / f"codex-{os_name}-{cpu}" / "vendor"
    if not vendor.is_dir():
        return None
    for binary in sorted(vendor.glob(f"*/bin/codex{exe}")):
        if binary.is_file():
            return binary
    return None


# A program the system ends for what it is, as POSIX reports it (a negative
# return code): a build this processor cannot run (SIGILL — an x64 build that
# needs AVX under Rosetta), a binary that cannot be mapped (SIGBUS, SIGSEGV),
# a call the kernel refuses (SIGSYS). A crash in the middle of a status look
# reads the same until the next look; SIGKILL and the like say nothing about
# the program.
CANNOT_RUN_SIGNALS = frozenset(-int(getattr(signal, name)) for name in ("SIGILL", "SIGBUS", "SIGSEGV", "SIGSYS")
                               if hasattr(signal, name))


def signal_words(returncode: int) -> str:
    """The system's words for the signal that ended a process."""
    return signal.strsignal(-returncode) or f"signal {-returncode}"


def _does_not_run(binary: Path, name: str) -> Optional[str]:
    """Why the installed program does not run here (`--version`, its
    updates shut), or None when it does."""
    kwargs = native_popen_kwargs(agent_env())
    kwargs.update(capture_output=True, text=True, encoding="utf-8", errors="replace",
                  stdin=subprocess.DEVNULL, timeout=60)
    try:
        result = subprocess.run([str(binary), "--version"], **kwargs)
    except OSError as e:
        return f"The installed {name} program does not run on this computer: {e}"
    except subprocess.TimeoutExpired:
        return f"The installed {name} program did not answer --version within a minute."
    if result.returncode in CANNOT_RUN_SIGNALS:
        return f"The installed {name} program was ended by the system: {signal_words(result.returncode)}"
    if result.returncode != 0:
        said = (result.stderr or result.stdout or "").strip()[-300:]
        return (f"The installed {name} program exited with code {result.returncode}"
                + (f": {said}" if said else "."))
    logger.info("%s runs here: %s", name, result.stdout.strip()[:80])
    return None


def install_pinned(npm: Path, prefix: Path, cli: str) -> Tuple[bool, str]:
    """`npm ci` of the release's package.json and lockfile for `cli`
    (`claude-code`, `codex`), in a folder beside `prefix` that takes its
    place only once it is complete and its program runs — a failed install
    (offline, a program that does not run here) leaves the CLI that was
    there. The platform is named (`npm_platform`) and the vendor's scripts
    stay off, so neither the person's npm config nor the Node that runs npm
    decides what lands (module doc). Long-running and network-bound: a
    worker thread's. Returns (ok, message)."""
    name = CLI_NAMES[cli]
    staging = prefix.with_name(prefix.name + ".next")
    try:
        _remove(staging)
        staging.mkdir(parents=True)
        for f in PINNED_FILES:
            shutil.copyfile(AGENT_TREES / cli / f, staging / f)
    except OSError as e:
        return False, f"Install failed: {e}"
    os_name, cpu = npm_platform()
    # npm, not an agent: the person's own settings of it stay (npm_config_*)
    kwargs = native_popen_kwargs(os.environ.copy())
    kwargs.update(capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600)
    try:
        result = subprocess.run([str(npm), "ci", "--prefix", str(staging), "--no-audit", "--no-fund",
                                 "--ignore-scripts", "--include=optional",
                                 f"--os={os_name}", f"--cpu={cpu}"], **kwargs)
    except subprocess.TimeoutExpired:
        _remove_quietly(staging)
        return False, "Install timed out after 10 minutes. Check internet connection."
    except OSError as e:
        _remove_quietly(staging)
        return False, f"Install failed: {e}"
    if result.returncode != 0:
        _remove_quietly(staging)
        err = (result.stderr or result.stdout or "").strip()
        # npm errors are verbose — the tail usually has the cause
        return False, err[-600:] if err else f"npm exited with code {result.returncode}"
    binary = native_binary(staging / "node_modules", cli)
    if binary is None:
        _remove_quietly(staging)
        return False, f"The download brought no {name} program for this computer ({os_name}-{cpu}). Try again."
    failure = _does_not_run(binary, name)
    if failure is not None:
        _remove_quietly(staging)
        return False, failure
    # On Windows a rename meets a file another process holds (a scanner
    # reading the fresh tree, a CLI still running): the CLI that was there
    # is put back, never left under another name.
    old = prefix.with_name(prefix.name + ".old")
    try:
        _remove(old)
        if prefix.exists():
            prefix.rename(old)
    except OSError as e:
        _remove_quietly(staging)
        return False, f"The installed CLI could not be moved aside: {e}"
    try:
        staging.rename(prefix)
    except OSError as e:
        _remove_quietly(staging)
        if old.exists() and not prefix.exists():
            try:
                old.rename(prefix)
            except OSError as back:
                logger.error(f"The installed CLI stays at {old}, not put back: {back}")
                return False, f"The new CLI could not take the installed one's place ({e}), and the old one stays at {old}"
        return False, f"The new CLI could not take the installed one's place: {e}"
    _remove_quietly(old)
    return True, "installed"


def _remove_quietly(path: Path) -> None:
    """A leftover beside the prefix removed; one a process still holds stays
    for the next install to remove, said in the log."""
    try:
        _remove(path)
    except OSError as e:
        logger.warning(f"{path} was left in place: {e}")


def native_popen_kwargs(env: dict) -> dict:
    """Popen setup for a sign-in spawned by a native process (the launcher):
    the given env with the CLIs' updates shut, no console flash on Windows.
    The backend adds the Docker user demotion on top through the assistant
    runners' own spawn setup."""
    env.update(UPDATES_SHUT)
    kwargs = {"env": env}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    return kwargs


def parse_output(agent: str, text: str, since: int = 0) -> dict:
    """What the CLI has told the user so far: the link to open, the device
    code to type (codex device flow), whether a pasted code is accepted
    (claude): at a prompt shown after `since`, where the output after the
    last code taken starts (AgentLogin.take_code). Parsed over the whole
    accumulated output, not per line — the claude prompt ends without a
    newline."""
    after = _ANSI_RE.sub("", text[since:]).replace("\r", "")
    text = _ANSI_RE.sub("", text).replace("\r", "")
    url = None
    m = _URL_RE.search(text)
    if m:
        url = m.group(0).rstrip(".,)")
    code = None
    if agent == "codex":
        cm = _DEVICE_CODE_RE.search(text)
        if cm:
            code = cm.group(1)
    return {
        "url": url,
        "code": code,
        "accepts_code": agent == "claude" and _CLAUDE_CODE_PROMPT in after,
    }


def failure_message(text: str) -> str:
    """The CLI's last word on a non-zero exit, without the paste prompt it
    shares a line with ("Paste code here if prompted > Login failed: …")."""
    text = _ANSI_RE.sub("", text).replace("\r", "")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return "The sign-in process exited without a message."
    last = lines[-1]
    if _CLAUDE_CODE_PROMPT in last and ">" in last:
        last = last.split(">", 1)[1].strip()
    return last or "The sign-in process exited without a message."


# -- what a kill ends (B-455) ---------------------------------------------------
#
# Through an npm shim the CLI is a grandchild of the process the node spawns
# (claude.cmd → cmd.exe → claude.exe; codex → node codex.js → codex), and
# ending that process alone left the CLI alive, its pipe open, able to finish
# a device code after the page said the run had ended. On POSIX every sign-in
# is a session of its own and a kill ends all of it. On Windows a
# shim (.cmd, .bat) runs in a Job object, created suspended, put in the job,
# then resumed — so nothing it starts is outside it — and a kill ends the
# job; the CLI's own binary, the direct child, is ended alone. Both CLIs open
# the browser from the CLI itself (ShellExecuteExW, rundll32 url.dll,
# Start-Process, read in 2.1.351 and 0.178.0): a browser started cold that
# way is inside the job, and ending the job would close it with every tab, so
# the job is only where the CLI is a grandchild. On macOS LaunchServices
# starts the browser under launchd, outside the session.
#
# An assistant's chat turn is ended the same way (B-456, a sign-out of the
# token that started it): its CLI and the MCP servers the CLI starts, whose
# tools reach the backend under the host's key. A turn opens no browser, so
# on Windows every turn is in a job (spawn_whole, end_whole).

_SHIMS = (".cmd", ".bat")
_CREATE_SUSPENDED = 0x00000004


def _is_shim(cmd: list) -> bool:
    return sys.platform == "win32" and Path(str(cmd[0])).suffix.lower() in _SHIMS


@functools.lru_cache(maxsize=1)
def _kernel32():
    """kernel32 with the prototypes a sign-in's job needs (handles are
    pointer-wide: an undeclared restype would cut them to 32 bits), and the
    Toolhelp thread record."""
    import ctypes
    from ctypes import wintypes

    class THREADENTRY32(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ThreadID", wintypes.DWORD), ("th32OwnerProcessID", wintypes.DWORD),
                    ("tpBasePri", wintypes.LONG), ("tpDeltaPri", wintypes.LONG),
                    ("dwFlags", wintypes.DWORD)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    for fn, res, args in (
            ("CreateJobObjectW", wintypes.HANDLE, (wintypes.LPVOID, wintypes.LPCWSTR)),
            ("OpenProcess", wintypes.HANDLE, (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)),
            ("AssignProcessToJobObject", wintypes.BOOL, (wintypes.HANDLE, wintypes.HANDLE)),
            ("TerminateJobObject", wintypes.BOOL, (wintypes.HANDLE, wintypes.UINT)),
            ("CreateToolhelp32Snapshot", wintypes.HANDLE, (wintypes.DWORD, wintypes.DWORD)),
            ("Thread32First", wintypes.BOOL, (wintypes.HANDLE, ctypes.POINTER(THREADENTRY32))),
            ("Thread32Next", wintypes.BOOL, (wintypes.HANDLE, ctypes.POINTER(THREADENTRY32))),
            ("OpenThread", wintypes.HANDLE, (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)),
            ("ResumeThread", wintypes.DWORD, (wintypes.HANDLE,)),
            ("CloseHandle", wintypes.BOOL, (wintypes.HANDLE,))):
        getattr(k32, fn).restype, getattr(k32, fn).argtypes = res, args
    return k32, THREADENTRY32


def _windows_job(pid: int):
    """A Job object holding the suspended process `pid`, then that process
    resumed (its threads, by the documented Toolhelp walk: Popen keeps no
    thread handle). Returns the job's handle; raises OSError when the job
    cannot hold it or nothing was resumed — the caller ends the process."""
    import ctypes
    k32, THREADENTRY32 = _kernel32()
    process_set_quota, process_terminate, thread_suspend_resume, snapthread = 0x0100, 0x0001, 0x0002, 0x4
    invalid_handle, resume_failed = ctypes.c_void_p(-1).value, 0xFFFFFFFF
    job = k32.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    process = k32.OpenProcess(process_set_quota | process_terminate, False, pid)
    resumed, error = 0, None
    try:
        if not process or not k32.AssignProcessToJobObject(job, process):
            error = ctypes.WinError(ctypes.get_last_error())
        else:
            snap = k32.CreateToolhelp32Snapshot(snapthread, 0)
            if snap == invalid_handle:
                error = ctypes.WinError(ctypes.get_last_error())
            else:
                entry = THREADENTRY32()
                entry.dwSize = ctypes.sizeof(THREADENTRY32)
                more = k32.Thread32First(snap, ctypes.byref(entry))
                while more:
                    if entry.th32OwnerProcessID == pid:
                        thread = k32.OpenThread(thread_suspend_resume, False, entry.th32ThreadID)
                        if thread:
                            resumed += k32.ResumeThread(thread) != resume_failed
                            k32.CloseHandle(thread)
                    more = k32.Thread32Next(snap, ctypes.byref(entry))
                k32.CloseHandle(snap)
                if not resumed:
                    error = OSError(f"no thread of process {pid} could be resumed")
    finally:
        if process:
            k32.CloseHandle(process)
    if error is not None:
        k32.TerminateJobObject(job, 1)
        k32.CloseHandle(job)
        raise error
    return job


def spawn_whole(cmd: list, kwargs: dict, in_job: bool):
    """`cmd` spawned (Popen `kwargs`) so that end_whole ends all it starts: on
    POSIX a session of its own, on Windows with `in_job` a Job object that
    holds it before its first instruction (created suspended, put in the
    job, resumed). Returns (the process, its job or None). A job that cannot
    hold it ends the process, waits for it and raises OSError."""
    kwargs = dict(kwargs)
    if in_job:
        kwargs["creationflags"] = kwargs.get("creationflags", 0) | _CREATE_SUSPENDED
    elif sys.platform != "win32":
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)
    if not in_job:
        return proc, None
    try:
        return proc, _windows_job(proc.pid)
    except OSError:
        # Created suspended: it ends only by a kill, and is waited for only
        # once that kill went through
        try:
            proc.kill()
        finally:
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None:
                    pipe.close()
        proc.wait()
        raise


def _session(leader: int) -> set:
    """The pids of the session `leader` leads, its own among them."""
    pids = set()
    for pid in psutil.pids():
        try:
            if os.getsid(pid) == leader:
                pids.add(pid)
        except OSError:
            continue                 # ended since it was listed
    return pids


def _end_session(leader: int) -> List[int]:
    """Every process of the session killed, a look after a look until one
    finds none that was not killed yet: a killed process starts nothing
    more, so the last look misses none. Their pids but `leader`'s."""
    killed: set = set()
    while found := _session(leader) - killed:
        for pid in found:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                continue
        killed |= found
    if not killed:
        raise ProcessLookupError(f"no process of session {leader} is left")
    return sorted(killed - {leader})


def end_whole(proc: subprocess.Popen, job) -> List[int]:
    """End what spawn_whole started: its job, its session, or on Windows
    with no job the process alone. The session and not the process group:
    codex puts each MCP server in a group of its own, and one that does not
    leave at the end of its input outlived the group's kill (measured on
    0.174 and 0.178). A kill and no wait: returns the pids it ended beside
    `proc` on POSIX, for `reap` once `proc` is waited for; raises OSError
    (ProcessLookupError: nothing left) for the caller to say."""
    if job is not None:
        k32 = _kernel32()[0]
        if not k32.TerminateJobObject(job, 1):
            import ctypes
            raise ctypes.WinError(ctypes.get_last_error())
    elif sys.platform != "win32":
        return _end_session(proc.pid)
    else:
        proc.kill()
    return []


def reap(pids: List[int]) -> None:
    """Take the exits of what end_whole ended beside its process, once that
    one is waited for. They fall to the first process, and in the node's
    container that is this one: untaken, each stayed a zombie until the
    container's restart. Anywhere else the system's own takes them. In the
    pids' order, a parent before its child, which falls here only then."""
    if os.getpid() != 1:
        return
    for pid in pids:
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            continue                 # its parent took it before it ended too


def close_job(job) -> None:
    """A job's handle, once nothing will end it (its process waited for)."""
    if job is not None:
        _kernel32()[0].CloseHandle(job)


class AgentLogin:
    """One sign-in at a time for one agent. `start()` on a finished
    instance starts over; on a running one it returns the current
    snapshot, so a second click is harmless.

    `stored(started_at)` is the caller's look at the CLI's store after a
    run this driver killed (the page's Cancel, the deadline, a sign-out):
    True when the run left a credential there — a CLI killed between storing
    it and its exit, or one the kill did not reach in time. Such a run ends
    `completed`, as one that exited 0 does, and says it was stopped too
    (`cancelled`, `timed_out`): its sign-in is the caller's to report."""

    def __init__(self, agent: str, cmd: list, popen_kwargs: dict,
                 on_change: Optional[Callable[[dict], None]] = None,
                 flow: str = "browser", deadline: float = DEADLINE_SECONDS,
                 stored: Optional[Callable[[float], bool]] = None):
        self.agent = agent
        self.flow = flow
        self._cmd = list(cmd)
        self._popen_kwargs = dict(popen_kwargs)
        self._on_change = on_change
        self._deadline = deadline
        self._stored = stored
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._job = None
        self._ended_beside: List[int] = []
        self._timer: Optional[threading.Timer] = None
        self._text = ""
        self._cancelled = False
        self._cancelled_by: Optional[str] = None
        self._timed_out = False
        self._code_sent = False
        self._code_mark = 0
        self._parsed = parse_output(agent, "")
        self._error: Optional[str] = None
        self._exit_code: Optional[int] = None
        self._ending = False             # its process exited; its end is being read
        self._completed = False
        self._started_at: Optional[float] = None

    # -- state ---------------------------------------------------------

    def snapshot(self) -> dict:
        with self._lock:
            return self._snapshot_locked()

    @property
    def running(self) -> bool:
        return self.snapshot()["running"]

    # -- control -------------------------------------------------------

    def start(self) -> dict:
        with self._lock:
            if self._proc is not None and self._exit_code is None:
                return self._snapshot_locked()
            kwargs = dict(self._popen_kwargs)
            # The pipes are ours, in bytes: a caller's text-mode setup
            # (the assistant runners spawn their chat turns with
            # text=True) would wrap stdout in a TextIOWrapper, which has
            # no read1 and would decode a half-received prompt.
            for key in ("text", "encoding", "errors", "universal_newlines", "bufsize"):
                kwargs.pop(key, None)
            kwargs.update(stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT)
            self._text = ""
            self._cancelled = False
            self._cancelled_by = None
            self._timed_out = False
            self._code_sent = False
            self._code_mark = 0
            self._parsed = parse_output(self.agent, "")
            self._error = None
            self._exit_code = None
            self._ending = False
            self._completed = False
            self._started_at = time.time()
            proc, job = spawn_whole(self._cmd, kwargs, in_job=_is_shim(self._cmd))
            self._proc, self._job = proc, job
            self._timer = threading.Timer(self._deadline, self._expire)
            self._timer.daemon = True
            self._timer.start()
            logger.info("%s sign-in started (%s flow, pid %s%s)", self.agent, self.flow, proc.pid,
                        ", a shim in a job" if job is not None else "")
        threading.Thread(target=self._read, args=(proc,), daemon=True,
                         name=f"{self.agent}-signin").start()
        return self.snapshot()

    def take_code(self, code: str) -> Callable[[], None]:
        """The code the platform page showed, taken for the CLI's stdin at
        the prompt it answers: a second is taken only at a prompt shown
        after it (parse_output's `since`), so the pipe holds at most one
        code the CLI has not read. Returns its write, which the caller runs
        under no lock — this one's or the grant's (routers/settings): a CLI
        that stopped reading blocks that write alone, and the deadline still
        ends the run (_expire takes this lock)."""
        code = code.strip()
        if not code:
            raise ValueError("Paste the code first")
        with self._lock:
            proc = self._proc
            if proc is None or self._exit_code is not None or self._ending:
                raise RuntimeError("No sign-in is in progress")
            if not self._parsed["accepts_code"]:
                raise RuntimeError("This sign-in does not take a pasted code")
            self._code_sent = True
            self._code_mark = len(self._text)
            self._parsed = {**self._parsed, "accepts_code": False}

        def write() -> None:
            try:
                proc.stdin.write((code + "\n").encode("utf-8"))
                proc.stdin.flush()
            except (OSError, ValueError) as e:      # ValueError: the reader closed it at the exit
                raise RuntimeError("The sign-in process has already exited") from e
        return write

    def cancel(self, by: Optional[str] = None) -> None:
        """End the run: the page's Cancel, or `by` the node itself — its
        name for why, which the run's end carries (`cancelled_by`) for the
        page to say."""
        with self._lock:
            if self._proc is None or self._exit_code is not None or self._ending:
                return
            self._cancelled = True
            self._cancelled_by = by
            self._kill_locked()

    # -- internals -----------------------------------------------------

    def _snapshot_locked(self) -> dict:
        running = self._proc is not None and self._exit_code is None
        return {
            "agent": self.agent,
            "flow": self.flow,
            "running": running,
            "url": self._parsed["url"],
            "code": self._parsed["code"],
            "accepts_code": running and not self._ending and self._parsed["accepts_code"],
            "error": self._error,
            "timed_out": self._timed_out,
            "cancelled": self._cancelled,
            "cancelled_by": self._cancelled_by,
            "exit_code": self._exit_code,
            # The CLI exited 0, or a run the driver killed left a credential
            # in the store (`stored`): either way a fresh sign-in.
            "completed": self._completed,
            # A code went in from the page — else a browser callback ended
            # it (the tab the CLI opened itself, on the launcher).
            "code_sent": self._code_sent,
            "started_at": self._started_at,
        }

    def _expire(self) -> None:
        with self._lock:
            if self._proc is None or self._exit_code is not None or self._ending:
                return
            self._timed_out = True
            self._kill_locked()
        logger.warning("%s sign-in timed out after %ds", self.agent, self._deadline)

    def _kill_locked(self) -> None:
        """End the run under way — its whole session on POSIX, its job
        on Windows when it is a shim, the CLI itself otherwise (§ what a
        kill ends). Under the lock the run's end takes to close the job, so
        a handle is never ended after it was closed: a kill and no wait."""
        try:
            self._ended_beside += end_whole(self._proc, self._job)
        except ProcessLookupError:
            logger.debug("%s sign-in: nothing left to end", self.agent)
        except OSError as e:
            logger.warning("%s sign-in could not be ended: %s", self.agent, e)

    def _read(self, proc: subprocess.Popen) -> None:
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        stream = proc.stdout
        reader_failed = False
        try:
            while True:
                chunk = stream.read1(4096)
                if not chunk:
                    break
                piece = decoder.decode(chunk)
                if not piece:
                    continue
                with self._lock:
                    self._text += piece
                    parsed = parse_output(self.agent, self._text, self._code_mark)
                    changed = parsed != self._parsed
                    self._parsed = parsed
                if changed:
                    self._notify()
        except Exception:
            # Without a reader the CLI would block on a full pipe and the
            # sign-in would look alive forever: end it and say so.
            logger.exception("%s sign-in reader failed", self.agent)
            reader_failed = True
            with self._lock:
                self._kill_locked()
        rc = proc.wait()
        with self._lock:
            # From here a Cancel or the deadline has nothing to end, and
            # changes nothing the end reads (the store's look takes seconds)
            self._ending = True
            offered = self._parsed["accepts_code"]
            killed = reader_failed or self._timed_out or self._cancelled
            started_at = self._started_at
        if offered:
            self._notify()                   # the code box goes: nothing reads a code now
        landed = rc != 0 and killed and self._landed(started_at)
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            close_job(self._job)
            self._job = None
            reap(self._ended_beside)
            self._exit_code = rc
            self._completed = rc == 0 or landed
            if self._completed:
                self._error = None
            elif reader_failed:
                self._error = "Sautium could not read the sign-in process — see the log."
            elif self._timed_out:
                self._error = "Sign-in timed out — start again when you are ready."
            elif self._cancelled:
                self._error = None
            else:
                self._error = failure_message(self._text)
            try:
                proc.stdin.close()
            except OSError:
                pass
        if landed:
            logger.warning("%s sign-in was stopped, but the CLI had stored its credential first: "
                           "a sign-in, said as one", self.agent)
        if self._error:
            logger.warning("%s sign-in ended: rc=%s — %s", self.agent, rc, self._error)
        else:
            how = ""
            if self._cancelled:
                how = f" (cancelled: {self._cancelled_by})" if self._cancelled_by else " (cancelled)"
            logger.info("%s sign-in ended: rc=%s%s", self.agent, rc, how)
        self._notify()

    def _landed(self, started_at: float) -> bool:
        """After a kill: the caller's look at the store (`stored`), as a
        completion's end looks. A look that fails is no evidence, and the
        run still ends."""
        if self._stored is None:
            return False
        try:
            return bool(self._stored(started_at))
        except Exception:
            logger.exception("%s sign-in: the store could not be read after the kill", self.agent)
            return False

    def _notify(self) -> None:
        if self._on_change is None:
            return
        try:
            self._on_change(self.snapshot())
        except Exception:
            logger.exception("%s sign-in on_change failed", self.agent)
