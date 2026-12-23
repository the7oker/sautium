"""OpenAI Codex CLI detection, install and sign-in.

Codex mirror of `claude_code.py` — state detection, npm install into a
per-user prefix, and the headless sign-in (`desktop/agent_login.py`).
The install needs the native host (launcher mode); the sign-in runs on
every runtime — in Docker the CLI is baked into the image and the
device-code flow stands in for the browser callback the container's
localhost cannot receive.

Auth model (differs from Claude Code): the CLI reads ONLY
`$CODEX_HOME/auth.json` — a bare OPENAI_API_KEY env var is ignored
(measured on codex-cli 0.149: requests go out with no Authorization
header at all). Subscription sign-in (`codex login`) and
`codex login --with-api-key` both materialize that file. The runner
auto-creates it from OPENAI_API_KEY when missing, so an absent
auth.json with a key at hand counts as signed in. Whether the file
works is the CLI's to say — `codex login status` and every call
(`auth`, the same verdict as claude_code.auth): the status command
reads presence more than validity (codex-cli 0.162 calls an auth.json
of `{}` logged in), so the refused calls are what catch a dead one.
"""

from __future__ import annotations

import json
import logging
import math
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable, Optional, Tuple

from claude_code import (
    STATUS_TIMEOUT_SECONDS,
    AgentAuth,
    is_launcher_mode,
    would_not_start,
)

logger = logging.getLogger(__name__)


# --- Codex binary location ---------------------------------------------------

def get_codex_prefix() -> Path:
    """Per-user prefix where `npm install` places Codex so we don't
    pollute the user's global node_modules. Sibling of claude-prefix."""
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return base / "Sautium" / "codex-prefix"


def get_codex_executable() -> Optional[Path]:
    """Path to the codex CLI. Prefers the native binary (skips the
    node shim hop); a shim is the fallback. The assistant prompt travels
    as an instructions file on disk, so codex's argv is its flags and the
    chat's message — under cmd.exe's 8191-character cap through a shim,
    under CreateProcessW's 32,767 for the binary. The binary is the
    platform package's (agent_login.native_binary), HOISTED next to
    @openai/codex on a local `--prefix` install and NESTED inside it on a
    global one (measured both, 2026-08-23): every candidate node_modules
    is asked. Shim priority: the prefix's own node_modules/.bin before
    whatever is on PATH."""
    from desktop.agent_login import native_binary
    nm_candidates: list = []
    shim_candidates: list = []
    # Linux is the Docker node, whose CLI is the image's, on PATH: a prefix
    # under the node user's home is a folder that user's own agents can write
    if sys.platform != "linux":
        prefix_nm = get_codex_prefix() / "node_modules"
        nm_candidates += [
            prefix_nm,                                          # local --prefix: hoisted
            prefix_nm / "@openai" / "codex" / "node_modules",   # nested variant
        ]
        shim_names = ("codex.cmd", "codex") if sys.platform == "win32" else ("codex",)
        for name in shim_names:
            cand = prefix_nm / ".bin" / name
            if cand.is_file():
                shim_candidates.append(cand)

    path_shim = shutil.which("codex.cmd") if sys.platform == "win32" else None
    path_shim = path_shim or shutil.which("codex")
    if path_shim:
        shim_dir = Path(path_shim).parent
        for nm in (
            shim_dir / "node_modules",                 # win global: shim beside node_modules
            shim_dir.parent / "lib" / "node_modules",  # unix global: bin/../lib/node_modules
            shim_dir.parent,                           # shim in node_modules/.bin → parent IS node_modules
        ):
            nm_candidates += [nm, nm / "@openai" / "codex" / "node_modules"]
        shim_candidates.append(Path(path_shim))

    for nm in nm_candidates:
        native = native_binary(nm, "codex")
        if native is not None:
            return native
    return shim_candidates[0] if shim_candidates else None


# --- Auth --------------------------------------------------------------------

def codex_home() -> Path:
    """$CODEX_HOME, defaulting to <agent user home>/.codex. On Linux
    (incl. Docker) the CLI runs as AGENT_USER, the node's user, so the home
    is that user's, whoever the backend process runs as."""
    env_home = os.environ.get("CODEX_HOME")
    if env_home:
        return Path(env_home)
    home = Path.home()
    if sys.platform == "linux":
        try:
            import pwd
            from claude_code_runner import AGENT_USER
            home = Path(pwd.getpwnam(AGENT_USER).pw_dir)
        except (KeyError, ImportError) as e:
            logger.debug(f"AGENT_USER lookup failed, falling back to Path.home(): {e}")
    return home / ".codex"


def codex_auth_file() -> Path:
    return codex_home() / "auth.json"


def _cli_status() -> Optional[dict]:
    """`codex login status` for the store the chat turns use (exit 0 =
    logged in; the words go to stderr, and they name no account — how the
    node is signed in is codex_auth_method's), spawned like a turn — the
    agent user's CODEX_HOME in Docker. No auth.json with an API key at hand
    is signed in: the runner mints the file from it on first use.
    `cannot_run` when its program did not start (AgentAuth); None when the
    CLI gives no answer."""
    codex = get_codex_executable()
    if codex is None:
        return None
    if not codex_auth_file().is_file():
        from config import settings
        return {"signed_in": bool(settings.codex_mint_key), "account": None}
    from codex_runner import _spawn_kwargs
    from desktop.agent_login import CANNOT_RUN_SIGNALS, agent_env, signal_words
    kwargs = _spawn_kwargs(agent_env())
    kwargs.update(capture_output=True, timeout=STATUS_TIMEOUT_SECONDS)
    try:
        out = subprocess.run([str(codex), "login", "status"], **kwargs)
    except OSError as e:
        return {"cannot_run": would_not_start(e)}
    except subprocess.TimeoutExpired as e:
        logger.warning(f"codex login status did not answer: {e}")
        return None
    if out.returncode in CANNOT_RUN_SIGNALS:
        return {"cannot_run": signal_words(out.returncode)}
    return {"signed_in": out.returncode == 0, "account": None}


auth = AgentAuth("Codex", _cli_status)


def version_refused_answer(refusal: dict) -> str:
    """The chat's answer for a turn OpenAI refused for the CLI's version."""
    if refusal["minimum"]:
        return (f"Codex would not start: OpenAI now asks for version {refusal['minimum']} or newer, and "
                f"this Sautium carries {refusal['version']}. The next Sautium update brings a newer one.")
    return (f"Codex would not start: OpenAI no longer accepts version {refusal['version']}, the one this "
            f"Sautium carries. The next Sautium update brings a newer one.")


def codex_auth_method() -> Optional[str]:
    """Which credential a chat turn will actually run on:
      'chatgpt' — auth.json from a ChatGPT-subscription sign-in,
      'api_key' — auth.json minted from an API key,
      'env_key' — no auth.json yet; the runner will mint one from
                  OPENAI_API_KEY on first use,
      None      — nothing usable.
    Distinguishing chatgpt vs api_key matters in the UI: both render a
    green "ready", but only one bills the subscription."""
    f = codex_auth_file()
    if f.is_file():
        try:
            mode = json.loads(f.read_text(encoding="utf-8")).get("auth_mode")
        except (OSError, json.JSONDecodeError) as e:
            logger.debug(f"codex auth.json unreadable: {e}")
            mode = None
        return "chatgpt" if mode == "chatgpt" else "api_key"
    from config import settings
    if settings.codex_mint_key:
        return "env_key"
    return None


def chatgpt_stored_since(started_at: float) -> bool:
    """A killed `codex login` that still signed in: an auth.json of a
    ChatGPT sign-in written since the run started (the login removes the
    file before it authorizes anything, so one there and that new is the
    run's own — a key minted meanwhile is `api_key`). The second is floored:
    a file system that keeps whole seconds stamps a write in the run's first
    second before its start."""
    try:
        written = codex_auth_file().stat().st_mtime
    except FileNotFoundError:
        return False
    return written >= math.floor(started_at) and codex_auth_method() == "chatgpt"


# --- State machine -----------------------------------------------------------

def get_state(fresh: bool = False) -> str:
    """One of: 'host_unsupported', 'node_missing', 'codex_missing',
    'version_refused', 'cannot_run', 'not_authed', 'ready'. `fresh` asks the
    CLI again (an explicit look). Same fact-based-first ordering as
    claude_code.get_state() — a present CLI whose version OpenAI refused is
    'version_refused', one whose program would not start at the look
    'cannot_run', one that is signed out is 'not_authed' on every
    runtime, 'host_unsupported' is a container without the CLI,
    'node_missing' a launcher that fetches no Node (Linux) and finds none
    of 18+."""
    codex = get_codex_executable()
    if codex is not None and auth.version_refused() is not None:
        return "version_refused"
    if codex is not None:
        signed_in = auth.signed_in(fresh)
        if auth.cannot_run() is not None:
            return "cannot_run"
        if signed_in:
            return "ready"
    if not is_launcher_mode():
        return "not_authed" if codex is not None else "host_unsupported"
    from desktop.db_init import fetches_node, node_serves
    if not fetches_node() and not node_serves():
        return "node_missing"
    if codex is None:
        return "codex_missing"
    return "not_authed"


# --- Install -----------------------------------------------------------------

def install_codex_runtime() -> Tuple[bool, str]:
    """Codex into its prefix at the release's pin (agent_login.install_pinned),
    its program run before it is kept — then the CLI asked again, as for
    Claude Code. Long-running and network-bound — caller must run from a
    worker thread."""
    from desktop.agent_login import install_pinned
    from desktop.utils import get_npm_executable
    npm = get_npm_executable()
    if npm is None:
        return False, "Node.js not found. Install Node 18+ first."
    ok, msg = install_pinned(npm, get_codex_prefix(), "codex")
    if not ok:
        return False, msg
    auth.signed_in(fresh=True)
    return True, "Codex installed"


# --- Sign in -----------------------------------------------------------------

# The one sign-in per process — see claude_code._signin.
_signin = None


def prepare_signin(on_change, device: bool) -> Callable[[], dict]:
    """`codex login` (browser callback on localhost:1455) or `codex login
    --device-auth` (a code typed on OpenAI's page) made ready with the chat
    turns' own spawn setup: the binary resolved. Returns the start — the
    spawn alone, which a route runs under the token that asked
    (routers/auth.act_as_signer). Inside a container only the device flow
    can finish — the browser cannot reach the container's localhost — so
    the flag is forced there. A running sign-in of the same flow is
    returned as is; asking for the other flow replaces it.

    Unlike `claude auth login`, `codex login` deletes the existing
    auth.json the moment it starts (measured on 0.149 and 0.153, both
    flows), so a cancelled re-authorization leaves the node signed out
    of ChatGPT — the UI says so next to Reauthorize. Its exit reaches the
    verdict (`auth.signin_finished`) before `on_change` hears it, so a
    cancelled one reads as signed out at once — unless another flow has
    replaced it: the replaced one's exit says nothing about a store the
    new `codex login` is already rewriting."""
    if not is_launcher_mode():
        device = True
    flow = "device" if device else "browser"
    from desktop.agent_login import AgentLogin, agent_env, codex_login_command
    from codex_runner import _spawn_kwargs
    codex = get_codex_executable()
    if codex is None:
        raise RuntimeError("Codex CLI not installed")

    def changed(snap: dict) -> None:
        if not snap["running"] and _signin is driver:
            auth.signin_finished(snap["completed"])
        on_change(snap)

    driver = AgentLogin("codex", codex_login_command(codex, device),
                        _spawn_kwargs(agent_env()), on_change=changed, flow=flow,
                        stored=chatgpt_stored_since)

    def start() -> dict:
        global _signin
        if _signin is not None and _signin.running:
            if _signin.flow == flow:
                return _signin.snapshot()
            replaced, _signin = _signin, None
            replaced.cancel()
        _signin = driver
        return driver.start()
    return start


def signin_snapshot() -> Optional[dict]:
    return _signin.snapshot() if _signin is not None else None


def cancel_signin(by: Optional[str] = None, started_at: Optional[float] = None) -> Optional[dict]:
    """End the sign-in under way: the page's Cancel, or `by` the node (its
    reason, said at the run's end: AgentLogin.cancel) — the run started at
    `started_at` alone, when given."""
    if _signin is None:
        return None
    if started_at is None or _signin.snapshot()["started_at"] == started_at:
        _signin.cancel(by)
    return _signin.snapshot()
