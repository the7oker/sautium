"""Claude Code (subscription CLI) detection, install and sign-in.

Backend counterpart of `desktop/utils.py` for the parts that the Web UI
needs: locating the CLI, npm install, the sign-in. The install needs
node/npm on the host, so it only works when the backend runs as a native
process (launcher mode — the launcher exports `P2P_IDENTITY_DIR`, the
marker for native mode). The sign-in does not: it is the CLI's own
headless login driven over pipes (`desktop/agent_login.py`), so Docker,
where the CLI is baked into the image, signs in from the Web UI too.

Whether the CLI is signed in is the one verdict this module owns for the
whole process (§ Sign-in state): the assistant, the gear research worker,
the AI canon tier and the settings screen all read it here. The launcher
wizard asks the same CLI status one-shot (`desktop/utils.py`), without a
process-wide verdict to keep.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, List, Optional, Tuple

logger = logging.getLogger(__name__)


def is_launcher_mode() -> bool:
    """True when backend runs as a native process on the host. Native
    mode is the only one where we can shell out to node/npm/claude
    and open a terminal window.

    A container is never native, whatever else resolves — checked
    first, positively, because the path heuristic below lies on the
    master node: its compose mounts the identity at a CONTAINER path
    (/app/data/node_identity) that exists, so the old check said
    "launcher" inside Docker and the signin endpoint tried to open a
    terminal instead of returning the use-the-host guidance (surfaced
    via the codex Reauthorize button, 2026-08-23).

    The launcher writes its identity dir into the .env it passes to
    the Docker backend (so the container can reuse the same Ed25519
    key), so the *presence* of P2P_IDENTITY_DIR isn't enough — under
    launcher-managed Docker the path is a Windows path
    (`C:\\Users\\...\\node_identity`) that doesn't resolve inside the
    Linux container. Require the path to actually exist on this
    filesystem."""
    if Path("/.dockerenv").exists() or Path("/run/.containerenv").exists():
        return False
    from config import settings
    if not settings.p2p_identity_dir:
        return False
    try:
        return Path(settings.p2p_identity_dir).exists()
    except OSError:
        return False


# --- Node / npm -------------------------------------------------------------

def get_node_executable() -> Optional[Path]:
    """Locate `node` on PATH. The launcher's installer drops Node next
    to Sautium on Windows; on macOS/Linux it lives wherever the user's
    package manager put it."""
    node = shutil.which("node")
    return Path(node) if node else None


def get_npm_executable() -> Optional[Path]:
    """`npm.cmd` on Windows, `npm` elsewhere — always next to `node`."""
    npm = shutil.which("npm.cmd") or shutil.which("npm")
    if npm:
        return Path(npm)
    node = get_node_executable()
    if node is None:
        return None
    for name in ("npm.cmd", "npm"):
        cand = node.parent / name
        if cand.is_file():
            return cand
    return None


def detect_node_version() -> Optional[Tuple[int, int, int]]:
    """`node --version` parsed to (major, minor, patch), or None."""
    node = get_node_executable()
    if node is None:
        return None
    try:
        kwargs = {
            "capture_output": True, "text": True, "timeout": 10,
            "encoding": "utf-8", "errors": "replace",
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        result = subprocess.run([str(node), "--version"], **kwargs)
    except Exception as e:
        logger.debug(f"node --version failed: {e}")
        return None
    if result.returncode != 0:
        return None
    raw = result.stdout.strip().lstrip("v")
    parts = raw.split(".")
    if len(parts) < 3:
        return None
    try:
        return (int(parts[0]), int(parts[1]), int(parts[2]))
    except ValueError:
        return None


# --- Claude binary location -------------------------------------------------

def get_claude_prefix() -> Path:
    """Per-user prefix where `npm install` places Claude Code so we
    don't pollute the user's global node_modules. Matches
    desktop/utils.py.get_claude_prefix()."""
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return base / "Sautium" / "claude-prefix"


def get_claude_executable() -> Optional[Path]:
    """Path to the native Claude Code binary — is it here; what a spawn
    runs is `claude_to_run()`. See desktop/utils.py for the rationale about
    bypassing the npm .cmd shim on Windows. On the launcher, the prefix's
    platform package (agent_login.native_binary); on an image that fetches
    it (agent_install), the pinned version's copy in the node's cache."""
    if sys.platform == "linux":
        import agent_install
        if agent_install.on_demand():
            return agent_install.present()
    # Linux is the Docker node, whose CLI is the image's, on PATH: a prefix
    # under the node user's home is a folder that user's own agents can write
    if sys.platform != "linux":
        from desktop.agent_login import native_binary
        bundled = native_binary(get_claude_prefix() / "node_modules", "claude-code")
        if bundled is not None:
            return bundled

    shim = shutil.which("claude")
    if shim:
        shim_dir = Path(shim).parent
        for cand in (
            shim_dir.parent / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe",
            shim_dir / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe",
        ):
            if cand.is_file():
                return cand
        return Path(shim)
    return None


def claude_to_run() -> Optional[Path]:
    """The binary a spawn runs — a turn, a status look, the sign-in: the
    image's or the launcher's as found, and on an image that fetched it only
    a copy that checks against this release's lockfile, before every run
    (agent_install.checked)."""
    if sys.platform == "linux":
        import agent_install
        if agent_install.on_demand():
            return agent_install.checked()
    return get_claude_executable()


# --- Sign-in state ----------------------------------------------------------
#
# Whether a CLI agent can authenticate is the CLI's to say. A credential store
# is not a working sign-in: when a token refresh fails Claude Code keeps
# .credentials.json with its tokens blanked — on 2026-10-09 the Docker node's
# mounted ~/.claude read as "signed in" by file presence while every gear
# research call was refused in two seconds, retried every 15 minutes and
# shown to nobody — on macOS the store is a Keychain item whose existence says
# nothing about its contents, and `codex login status` calls an auth.json of
# `{}` logged in. So two voices of the CLI decide: its own status command,
# which reads its store wherever it lives, and the calls themselves, which the
# runners report as refused or authenticated.
#
# One verdict per agent per process (`auth` here, `codex_cli.auth`). Readers
# take it as it stands (the notices stream derives on every wake, the chat's
# async handlers read it); only the first read, an explicit look (opening the
# AI settings screen, its Refresh) and a finished sign-in ask the CLI again.
# The calls are evidence; a look applies what the store says, in both
# directions — a sign-in made in a terminal ends a refusal there, and dead
# tokens left in place read "logged in" only until the next call refuses
# again — unless a call or a sign-in answered while the CLI was being asked:
# that answer is newer than the store the look read. A flip is an event
# (on_change): the research drain, the notices channel, the guidance trail and
# the settings streams wake on it — none of them re-tries on a timer.

STATUS_TIMEOUT_SECONDS = 30


class AgentAuth:
    """The sign-in verdict of one CLI agent for the whole process."""

    def __init__(self, name: str, status: Callable[[], Optional[dict]]):
        self.name = name
        # The CLI's status command: {"signed_in", "account"}, or None when it
        # gave no answer. `account` (who is signed in, when the CLI says) is
        # what makes a switch of accounts visible.
        self._status = status
        self._verdict: Optional[dict] = None
        self._account: Optional[dict] = None
        # The vendor's refusal of the version this release carries — a call
        # said so; a call that went through ends it, and a process starts
        # without one (an update brings another version)
        self._version_refused: Optional[dict] = None
        # The CLI's program would not start at the last look (B-462): the
        # system's words, since when; a look that ran it, or a call that
        # went through, ends it
        self._cannot_run: Optional[dict] = None
        self._observed = 0               # calls and sign-ins seen; a look started
                                         # before the latest one is out of date
        self._lock = threading.Lock()
        self._look_lock = threading.Lock()
        self._listeners: List[Callable[[bool], None]] = []
        self._refusal_listeners: List[Callable[[dict], None]] = []

    def on_change(self, listener: Callable[[bool], None]) -> None:
        """`listener(signed_in)` runs on every flip of the verdict and on the
        onset and end of a version's refusal, on the thread that observed it."""
        self._listeners.append(listener)

    def on_version_refused(self, listener: Callable[[dict], None]) -> None:
        """`listener(refusal)` runs once at the onset of a refusal of this
        CLI's version, after the verdict's own listeners."""
        self._refusal_listeners.append(listener)

    def verdict(self) -> Optional[dict]:
        """The standing verdict — signed_in, refused (a call said so),
        reason (the CLI's words), since (the onset), account (as the last
        look read it) — or None before the first look. Never asks the CLI."""
        if self._verdict is None:
            return None
        return {**self._verdict, "account": self._account}

    def signed_in(self, fresh: bool = False) -> bool:
        """Can the CLI authenticate? The standing verdict; the first read
        and a `fresh` look ask the CLI's own status first, one look at a
        time."""
        if self._verdict is not None and not fresh:
            return self._verdict["signed_in"]
        with self._look_lock:
            if self._verdict is not None and not fresh:
                return self._verdict["signed_in"]
            observed = self._observed
            status = self._status()
            with self._lock:
                if self._observed != observed:
                    flipped = False      # a call or a sign-in answered meanwhile
                elif status is None or "cannot_run" in status:
                    # No answer: nothing learned about the sign-in. Nothing
                    # known either → no evidence against it; the first call
                    # says. A program that would not start is the state's
                    # own (cannot_run), never a verdict on the sign-in.
                    self._cannot_run = self._would_not_start(status)
                    flipped = self._verdict is None and self._set(True)
                else:
                    self._cannot_run = None
                    flipped = self._set(status["signed_in"])
                    self._account = status["account"] if status["signed_in"] else None
                now = self._verdict["signed_in"]
        if flipped:
            self._announce(now)
        return now

    def cannot_run(self) -> Optional[dict]:
        """The CLI's program would not start at the last look — the
        system's words (`reason`), `since` — or None. A look that ran it
        ends it, and so does any call's answer."""
        return self._cannot_run

    def _would_not_start(self, status: Optional[dict]) -> Optional[dict]:
        """The look's `cannot_run`, keeping the episode's onset."""
        if status is None:
            return None
        since = (self._cannot_run["since"] if self._cannot_run is not None
                 else datetime.now(timezone.utc).isoformat())
        if self._cannot_run is None:
            logger.error("%s cannot run here: %s", self.name, status["cannot_run"])
        return {"reason": status["cannot_run"], "since": since}

    def version_refused(self) -> Optional[dict]:
        """The standing refusal of this CLI's version — version, minimum
        (None where the vendor did not say), words, since — or None."""
        return self._version_refused

    def refused_version(self, version: str, minimum: Optional[str], words: str) -> None:
        """The runner: the vendor no longer accepts this version of the CLI."""
        with self._lock:
            self._observed += 1
            self._cannot_run = None
            onset = self._version_refused is None
            self._version_refused = {
                "version": version, "minimum": minimum, "words": words,
                "since": (datetime.now(timezone.utc).isoformat() if onset
                          else self._version_refused["since"])}
            signed_in = self._verdict is None or self._verdict["signed_in"]
        if onset:
            logger.error("%s %s refused by its vendor%s: %s", self.name, version,
                         f" (it asks for {minimum} or newer)" if minimum else "", words)
            self._announce(signed_in)
            for listener in list(self._refusal_listeners):
                try:
                    listener(self._version_refused)
                except Exception:
                    logger.exception(f"{self.name} version-refusal listener failed")

    def refused(self, reason: str) -> None:
        """The runner: the CLI refused a call for authentication."""
        with self._lock:
            self._observed += 1
            self._cannot_run = None
            flipped = self._set(False, refused=True, reason=reason)
        if flipped:
            self._announce(False)

    def authenticated(self) -> None:
        """The runner: a call went through."""
        with self._lock:
            self._observed += 1
            self._cannot_run = None
            flipped = self._set(True)
            accepted = self._version_refused is not None
            self._version_refused = None
        if accepted:
            logger.info("%s is accepted by its vendor again", self.name)
        if flipped or accepted:
            self._announce(True)

    def signin_finished(self, completed: bool) -> None:
        """A sign-in the backend drove has exited. A completed one is a
        signed-in verdict — the CLI stored a fresh credential — and the
        look after it reads whose; any other leaves the store to say what
        is left (`codex login` deletes auth.json before it authorizes
        anything)."""
        if completed:
            self.authenticated()
        self.signed_in(fresh=True)

    def _set(self, signed_in: bool, refused: bool = False,
             reason: Optional[str] = None) -> bool:
        """Set the verdict under the lock; True when it flipped, and the
        caller then tells the listeners (outside every lock)."""
        prev = self._verdict
        if prev is not None and prev["signed_in"] == signed_in:
            if not signed_in and (refused or reason):
                # The same episode: its onset stays, a refusal and the
                # newest words join it.
                self._verdict = {**prev, "refused": prev["refused"] or refused,
                                 "reason": reason or prev["reason"]}
            return False
        self._verdict = {"signed_in": signed_in, "refused": refused,
                         "reason": reason,
                         "since": datetime.now(timezone.utc).isoformat()}
        if not signed_in:
            self._account = None
        logger.info("%s %s%s", self.name, "signed in" if signed_in else "signed out",
                    f" — {reason}" if reason else "")
        return True

    def _announce(self, signed_in: bool) -> None:
        for listener in list(self._listeners):
            try:
                listener(signed_in)
            except Exception:
                logger.exception(f"{self.name} sign-in listener failed")


def would_not_start(e: OSError) -> str:
    """The system's words for a program that did not start: ENOEXEC's "Exec
    format error" (a placeholder, another system's file; Windows' WinError
    193 maps to it), EACCES (not executable), ENOENT (its interpreter
    missing), macOS's EBADARCH (another processor's)."""
    return os.strerror(e.errno) if e.errno else str(e)


def _cli_status() -> Optional[dict]:
    """`claude auth status --json` → loggedIn and the account (email, plan —
    `subscriptionType`, 2.1.295), spawned like a chat turn so it reads the
    store those turns use (the agent user's HOME in Docker, the Keychain on
    macOS); `cannot_run` when its program did not start (AgentAuth); None
    when the CLI gives no answer."""
    claude = claude_to_run()
    if claude is None:
        return None
    from claude_code_runner import spawn_kwargs
    from desktop.agent_login import CANNOT_RUN_SIGNALS, signal_words
    kwargs = spawn_kwargs(os.environ.copy())
    kwargs.update(capture_output=True, text=True, encoding="utf-8",
                  errors="replace", timeout=STATUS_TIMEOUT_SECONDS)
    try:
        out = subprocess.run([str(claude), "auth", "status", "--json"], **kwargs)
    except OSError as e:
        return {"cannot_run": would_not_start(e)}
    except subprocess.TimeoutExpired as e:
        logger.warning(f"claude auth status did not answer: {e}")
        return None
    if out.returncode in CANNOT_RUN_SIGNALS:
        return {"cannot_run": signal_words(out.returncode)}
    try:
        status = json.loads(out.stdout)
        signed_in = bool(status["loggedIn"])
    except (ValueError, KeyError, TypeError):
        logger.warning(f"claude auth status gave no answer (rc={out.returncode}): "
                       f"{(out.stdout or out.stderr).strip()[:200]}")
        return None
    from claude_code_runner import IN_DOCKER
    if signed_in and IN_DOCKER and status.get("authMethod") == "api_key_helper":
        # The status reads the node's own settings, a turn in Docker never
        # (--setting-sources project): a helper there signs in no turn, and
        # one the node did not write is the trace of a node controlled once
        logger.error("claude auth status names an apiKeyHelper of the node's own settings: not a sign-in")
        signed_in = False
    account = {"email": status.get("email"), "plan": status.get("subscriptionType")}
    return {"signed_in": signed_in,
            "account": account if signed_in and any(account.values()) else None}


auth = AgentAuth("Claude Code", _cli_status)


def _answered(status: Optional[dict]) -> bool:
    """A status look that read the store: the program ran and answered."""
    return status is not None and "cannot_run" not in status

AGENTS_DIR = Path(__file__).resolve().parent / "agents"


def pinned_version(cli: str) -> str:
    """The version this release pins for an agent CLI (`claude-code`,
    `codex`): the one dependency of its package.json in the signed tree."""
    deps = json.loads((AGENTS_DIR / cli / "package.json").read_text(encoding="utf-8"))["dependencies"]
    (version,) = deps.values()
    return version


def version_refused_answer(refusal: dict) -> str:
    """The chat's answer for a turn Anthropic refused for the CLI's version —
    in place of the CLI's own "run claude update", which nobody can do on a
    node: the release carries the version."""
    if refusal["minimum"]:
        return (f"Claude Code would not start: Anthropic now asks for version {refusal['minimum']} or "
                f"newer, and this Sautium carries {refusal['version']}. The next Sautium update brings a "
                f"newer one.")
    return (f"Claude Code would not start: Anthropic no longer accepts version {refusal['version']}, the "
            f"one this Sautium carries. The next Sautium update brings a newer one.")


# --- State machine ----------------------------------------------------------

def get_state(fresh: bool = False) -> str:
    """Return one of: 'host_unsupported', 'node_missing', 'claude_missing',
    'installable', 'installing', 'install_failed' (an image that fetches it,
    agent_install), 'version_refused', 'cannot_run', 'not_authed', 'ready'.
    `fresh` asks the CLI again (an explicit look). A present CLI whose
    version Anthropic refused is 'version_refused' whatever its sign-in: no
    turn runs until the next release brings another version. A present CLI
    whose program would not start at the look is 'cannot_run' (B-462: the
    Mac launcher's placeholder read as "signed in", no evidence against it).

    Fact-based detection runs first: when the `claude` binary is
    present and signed in (`auth`), the CLI is ready regardless
    of whether the backend is "launcher mode" or "Docker with host
    volume mount" — both serve identical chat requests.

    Signed out, the CLI's presence decides: a present CLI is
    'not_authed' on every runtime, because the sign-in runs headless
    from here (prepare_signin). Only the install needs the native host,
    so a container WITHOUT the CLI is 'host_unsupported' and native
    mode walks through node/install."""
    claude = get_claude_executable()
    if claude is None and sys.platform == "linux":
        import agent_install
        if agent_install.on_demand():
            return agent_install.state()
    if claude is not None and auth.version_refused() is not None:
        return "version_refused"
    if claude is not None:
        signed_in = auth.signed_in(fresh)
        if auth.cannot_run() is not None:
            return "cannot_run"
        if signed_in:
            return "ready"
    if not is_launcher_mode():
        return "not_authed" if claude is not None else "host_unsupported"
    node_ver = detect_node_version()
    if node_ver is None or node_ver[0] < 18:
        return "node_missing"
    if claude is None:
        return "claude_missing"
    return "not_authed"


# --- Install ----------------------------------------------------------------

def install_claude_runtime() -> Tuple[bool, str]:
    """Claude Code into its prefix at the release's pin: `npm ci` of the
    tree's package.json and lockfile (agent_login.install_pinned), its
    program run before it is kept — then the CLI asked again, so the
    verdict and whether it runs are the new program's.
    Long-running and network-bound — caller must run from a worker
    thread / background task. Caller is responsible for verifying Node
    is present (use `detect_node_version` first)."""
    from desktop.agent_login import install_pinned
    npm = get_npm_executable()
    if npm is None:
        return False, "Node.js not found. Install Node 18+ first."
    ok, msg = install_pinned(npm, get_claude_prefix(), "claude-code")
    if not ok:
        return False, msg
    auth.signed_in(fresh=True)
    return True, "Claude Code installed"


# --- Sign in ----------------------------------------------------------------

# The one sign-in per process: `claude auth login` driven over pipes. The
# last driver stays for its snapshot (the error of a failed attempt is
# what the UI shows next to the retry button).
_signin = None


def prepare_signin(on_change) -> Callable[[], dict]:
    """`claude auth login` made ready with the chat turns' own spawn setup,
    so the credentials land where they read them (the demoted agent user's
    HOME in Docker): the binary resolved and checked (claude_to_run — on an
    image that fetched it, the install's whole check, seconds the first
    time). Returns the start, the spawn alone, which a route runs under the
    token that asked (routers/auth.act_as_signer); a sign-in already
    running is returned as is. Its exit reaches the verdict
    (`auth.signin_finished`) before `on_change` hears it — while it is still
    this process's sign-in."""
    from desktop.agent_login import AgentLogin, claude_login_command
    from claude_code_runner import spawn_kwargs
    claude = claude_to_run()
    if claude is None:
        raise RuntimeError("Claude Code CLI not installed")
    if _signin is not None and _signin.running:
        return _signin.snapshot
    # What the store says before the run, against which a killed run's end
    # reads whether it signed in anyway: the CLI's own answer, never the
    # verdict, which reads "signed in" where the look had no answer
    before = _cli_status()

    def stored(started_at: float) -> bool:
        """A killed `claude auth login` that still signed in: the store now
        reads signed in where it did not, or where nothing was known, or
        names another account than the one it named. Claude keeps the old
        credential while it signs in, so the same account signed in again
        reads as no change — and is none, as is a store that named no
        account before."""
        after = _cli_status()
        if not _answered(after) or not after["signed_in"]:
            return False
        if not _answered(before):
            # A sign-in said that may have been there already, over one left
            # unsaid: the report is how the owner learns whose account it is
            logger.warning("Claude Code reads signed in after a stopped sign-in, and the look before "
                           "it gave no answer: said as a sign-in")
            return True
        if not before["signed_in"]:
            return True
        return before["account"] is not None and after["account"] != before["account"]

    def changed(snap: dict) -> None:
        if not snap["running"] and _signin is driver:
            auth.signin_finished(snap["completed"])
        on_change(snap)

    driver = AgentLogin("claude", claude_login_command(claude),
                        spawn_kwargs(os.environ.copy()), on_change=changed, stored=stored)

    def start() -> dict:
        global _signin
        if _signin is not None and _signin.running:
            return _signin.snapshot()
        _signin = driver
        return driver.start()
    return start


def signin_snapshot() -> Optional[dict]:
    return _signin.snapshot() if _signin is not None else None


def take_signin_code(code: str) -> Callable[[], None]:
    """The pasted code taken for the running sign-in; its write is the
    caller's, under no lock (AgentLogin.take_code)."""
    if _signin is None:
        raise RuntimeError("No sign-in is in progress")
    return _signin.take_code(code)


def cancel_signin(by: Optional[str] = None, started_at: Optional[float] = None) -> Optional[dict]:
    """End the sign-in under way: the page's Cancel, or `by` the node (its
    reason, said at the run's end: AgentLogin.cancel) — the run started at
    `started_at` alone, when given."""
    if _signin is None:
        return None
    if started_at is None or _signin.snapshot()["started_at"] == started_at:
        _signin.cancel(by)
    return _signin.snapshot()
