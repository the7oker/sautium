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
(`UPDATES_SHUT`), and the launcher's install of a CLI at the release's pin
(`install_pinned`, B-174 point 2) — `npm ci` of the tree's own package.json
and lockfile, the version and hashes the signed release names, never "the
newest at install".
"""

from __future__ import annotations

import codecs
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Optional, Tuple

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


def install_pinned(npm: Path, prefix: Path, cli: str) -> Tuple[bool, str]:
    """`npm ci` of the release's package.json and lockfile for `cli`
    (`claude-code`, `codex`), in a folder beside `prefix` that takes its
    place only once it is complete — a failed install (offline) leaves the
    CLI that was there. Long-running and network-bound: a worker thread's.
    Returns (ok, message)."""
    staging = prefix.with_name(prefix.name + ".next")
    try:
        _remove(staging)
        staging.mkdir(parents=True)
        for name in PINNED_FILES:
            shutil.copyfile(AGENT_TREES / cli / name, staging / name)
    except OSError as e:
        return False, f"Install failed: {e}"
    kwargs = native_popen_kwargs(os.environ.copy())
    kwargs.update(capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600)
    try:
        result = subprocess.run([str(npm), "ci", "--prefix", str(staging), "--no-audit", "--no-fund"], **kwargs)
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


class AgentLogin:
    """One sign-in at a time for one agent. `start()` on a finished
    instance starts over; on a running one it returns the current
    snapshot, so a second click is harmless."""

    def __init__(self, agent: str, cmd: list, popen_kwargs: dict,
                 on_change: Optional[Callable[[dict], None]] = None,
                 flow: str = "browser", deadline: float = DEADLINE_SECONDS):
        self.agent = agent
        self.flow = flow
        self._cmd = list(cmd)
        self._popen_kwargs = dict(popen_kwargs)
        self._on_change = on_change
        self._deadline = deadline
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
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
            self._started_at = time.time()
            self._proc = subprocess.Popen(self._cmd, **kwargs)
            self._timer = threading.Timer(self._deadline, self._expire)
            self._timer.daemon = True
            self._timer.start()
            proc = self._proc
            logger.info("%s sign-in started (%s flow, pid %s)", self.agent, self.flow, proc.pid)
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
            if proc is None or self._exit_code is not None:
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
            proc = self._proc
            if proc is None or self._exit_code is not None:
                return
            self._cancelled = True
            self._cancelled_by = by
        self._kill(proc)

    # -- internals -----------------------------------------------------

    def _snapshot_locked(self) -> dict:
        running = self._proc is not None and self._exit_code is None
        return {
            "agent": self.agent,
            "flow": self.flow,
            "running": running,
            "url": self._parsed["url"],
            "code": self._parsed["code"],
            "accepts_code": running and self._parsed["accepts_code"],
            "error": self._error,
            "timed_out": self._timed_out,
            "cancelled": self._cancelled,
            "cancelled_by": self._cancelled_by,
            "exit_code": self._exit_code,
            # The CLI exited 0 on its own: it stored a fresh credential.
            "completed": self._exit_code == 0 and self._error is None,
            # A code went in from the page — else a browser callback ended
            # it (the tab the CLI opened itself, on the launcher).
            "code_sent": self._code_sent,
            "started_at": self._started_at,
        }

    def _expire(self) -> None:
        with self._lock:
            proc = self._proc
            if proc is None or self._exit_code is not None:
                return
            self._timed_out = True
        logger.warning("%s sign-in timed out after %ds", self.agent, self._deadline)
        self._kill(proc)

    @staticmethod
    def _kill(proc: subprocess.Popen) -> None:
        try:
            proc.kill()
        except OSError as e:
            logger.debug("sign-in process kill: %s", e)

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
            self._kill(proc)
        rc = proc.wait()
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self._exit_code = rc
            if reader_failed:
                self._error = "Sautium could not read the sign-in process — see the log."
            elif self._timed_out:
                self._error = "Sign-in timed out — start again when you are ready."
            elif self._cancelled:
                self._error = None
            elif rc != 0:
                self._error = failure_message(self._text)
            try:
                proc.stdin.close()
            except OSError:
                pass
        if self._error:
            logger.warning("%s sign-in ended: rc=%s — %s", self.agent, rc, self._error)
        else:
            how = ""
            if self._cancelled:
                how = f" (cancelled: {self._cancelled_by})" if self._cancelled_by else " (cancelled)"
            logger.info("%s sign-in ended: rc=%s%s", self.agent, rc, how)
        self._notify()

    def _notify(self) -> None:
        if self._on_change is None:
            return
        try:
            self._on_change(self.snapshot())
        except Exception:
            logger.exception("%s sign-in on_change failed", self.agent)
