"""
Utility functions for Sautium desktop launcher.
"""

import errno
import json
import logging
import os
import platform
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import NamedTuple, Optional, Tuple

import psutil

from desktop.agent_login import UPDATES_SHUT, native_binary

logger = logging.getLogger(__name__)


def get_project_root() -> Path:
    """The checkout this launcher runs from — desktop/ is one level below it.
    A packaged install is a checkout too: the macOS bundle and the Windows
    installer both put a clone in the data root and run `python -m desktop`
    there."""
    return Path(__file__).parent.parent


# The portable Node's program in its folder (db_init.install_node), and npm's:
# on Windows npm.cmd runs its sibling node.exe, on a Mac bin/npm finds node on
# PATH, which repair_gui_path gives bin/
_BUNDLED_NODE = {"win32": ("node.exe", "npm.cmd"), "darwin": ("bin/node", "bin/npm")}


def get_bundled_node_dir() -> Optional[Path]:
    """The portable Node the launcher unpacked beside the tree
    (db_init.install_node). None if not present, or on Linux."""
    names = _BUNDLED_NODE.get(sys.platform)
    candidate = get_project_root() / "node"
    if names and (candidate / names[0]).is_file():
        return candidate
    return None


# Where a Mac keeps the tools a person installed for themselves. Homebrew's
# own prefix first, Intel's second — both are checked because either can be
# the real one.
_MACOS_TOOL_DIRS = ("/opt/homebrew/bin", "/usr/local/bin")


def repair_gui_path() -> None:
    """On a Mac, put Sautium's own tools first on PATH, then the folders a
    person's own tools live in, when the launcher was started as a GUI app.

    Finder and the Dock hand a process /usr/bin:/bin:/usr/sbin:/sbin — a PATH
    that has never heard of Homebrew — while a terminal has already sourced a
    shell profile that puts it there. Every `shutil.which` in this process and
    every child that inherits this environment therefore answers differently
    depending on how the app was started, and the .app is the half where the
    answers are wrong: the wizard reports "Node.js not found" on a machine
    where node is installed and on PATH for its owner. Sautium's own ffmpeg,
    fpcalc, git and Node go ahead of both (db_init.media_tool_dirs), named
    before the first run has fetched them, so a tool that arrives is found.

    Called once at launcher start, so the fix lands in one place instead of at
    every lookup that would otherwise have to know about either.
    """
    if sys.platform != "darwin":
        return
    from desktop.db_init import media_tool_dirs
    ours = media_tool_dirs()
    current = [d for d in os.environ.get("PATH", "").split(os.pathsep) if d not in ours]
    theirs = [d for d in _MACOS_TOOL_DIRS if os.path.isdir(d) and d not in current]
    os.environ["PATH"] = os.pathsep.join(ours + theirs + current)
    logger.info("PATH for a GUI launch: Sautium's tools, then %s", ", ".join(theirs) or "the system's")


# Shared with the installer (desktop/installer/sautium.iss) and its bootstrap
# (desktop/windows/bootstrap.py): the shortcut carries the AppUserModelID, so
# its taskbar button and the running window are one; AppMutex is what Setup
# and Uninstall wait on before replacing the runtime this process runs from.
APP_USER_MODEL_ID = "Sautium.Launcher"
APP_MUTEX = "SautiumLauncher"

# MIRRORED: backend/static/app-shell.js SITE_URL (the Web UI cannot import
# this module); desktop/installer/sautium.iss carries it literally in
# AppPublisherURL / AppUpdatesURL. Update all three together.
SITE_URL = "https://sautium.net"

_app_mutex = None


def claim_windows_app_identity() -> None:
    """Windows only, before the first window. Without the explicit
    AppUserModelID the taskbar files a pythonw-hosted window under the
    interpreter's identity — a second button, its icon, "pin" pinning
    python — and without the mutex an upgrade could rewrite a runtime that
    is in use. The mutex is Setup's sign alone: that there is one launcher
    is one_launcher's to hold, a data folder."""
    if sys.platform != "win32":
        return
    import ctypes
    global _app_mutex
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    _app_mutex = ctypes.windll.kernel32.CreateMutexW(None, False, APP_MUTEX)


# SetErrorMode's flag: the system shows no dialog of its own for a critical
# error and hands the error to the process
SEM_FAILCRITICALERRORS = 0x0001


def fail_critical_errors() -> None:
    """Windows only, before the first child. A program this process starts
    that cannot load a DLL it imports ends at once with its status
    (0xC0000135) instead of waiting behind the system's "System Error"
    dialog for a person to press OK, which is how initdb waited on a clean
    Windows (WIN-VCRT-1). Every child inherits the error mode (subprocess
    never asks CREATE_DEFAULT_ERROR_MODE): PostgreSQL's programs, the
    backend and the tools it starts. What SetErrorMode's documentation
    advises every application to do at its start."""
    if sys.platform != "win32":
        return
    import ctypes
    kernel32 = ctypes.windll.kernel32
    kernel32.SetErrorMode(kernel32.GetErrorMode() | SEM_FAILCRITICALERRORS)


def get_node_executable() -> Optional[Path]:
    """Find a usable Node binary: bundled → PATH."""
    bundled = get_bundled_node_dir()
    if bundled is not None:
        return bundled / _BUNDLED_NODE[sys.platform][0]
    found = shutil.which("node")
    return Path(found) if found else None


def get_npm_executable() -> Optional[Path]:
    """Find npm alongside Node. Win: npm.cmd; Mac/Linux: npm."""
    bundled = get_bundled_node_dir()
    if bundled is not None:
        cand = bundled / _BUNDLED_NODE[sys.platform][1]
        if cand.is_file():
            return cand
    found = shutil.which("npm")
    if found:
        return Path(found)
    # Fallback: look next to node binary (some setups don't expose npm in PATH)
    node = get_node_executable()
    if node is not None:
        for name in ("npm.cmd", "npm"):
            cand = node.parent / name
            if cand.is_file():
                return cand
    return None


def detect_node_version() -> Optional[Tuple[int, int, int]]:
    """Return (major, minor, patch) from `node --version`, or None."""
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


def get_claude_prefix() -> Path:
    """Per-user prefix where `npm install` puts Claude Code so we don't
    pollute the user's global node_modules."""
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return base / "Sautium" / "claude-prefix"


def get_claude_executable() -> Optional[Path]:
    """Path to the native Claude Code binary, bypassing npm's shim.

    The .cmd shim on Windows runs through cmd.exe (8191-character limit,
    and its own parsing); the native binary is started by CreateProcessW
    (32,767). No call puts text on Claude's command line since 2026-11-19
    (the prompt is a file, the message stdin). Lookup order: the prefix's
    platform package (agent_login.native_binary — never its `bin/claude.exe`,
    a placeholder until the vendor's postinstall replaces it) → npm shim in
    PATH redirected to its sibling `bin/claude.exe` (an install of the
    person's own, its postinstall run) → raw shim as last resort."""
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


def detect_claude_cli() -> bool:
    """Check if Claude Code CLI is available (bundled prefix or PATH)."""
    return get_claude_executable() is not None


def claude_authenticated() -> bool:
    """True iff Claude Code says it is signed in — `claude auth status`,
    which reads the CLI's own store wherever it lives (the Keychain on
    macOS, ~/.claude/.credentials.json elsewhere). The store's presence
    says nothing: a refresh that fails leaves the file with its tokens
    blanked, and a Keychain item exists whatever it holds. The backend's
    verdict asks the same command (backend/claude_code.py)."""
    claude = get_claude_executable()
    if claude is None:
        return False
    env = os.environ.copy()
    env.update(UPDATES_SHUT)
    # Judged on the subscription the assistant bills, not a stray API key.
    env.pop("ANTHROPIC_API_KEY", None)
    kwargs = {"capture_output": True, "text": True, "encoding": "utf-8",
              "errors": "replace", "timeout": 30, "env": env}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        out = subprocess.run([str(claude), "auth", "status", "--json"], **kwargs)
        return bool(json.loads(out.stdout)["loggedIn"])
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as e:
        logger.debug(f"claude auth status gave no answer: {e}")
        return False


def claude_auth_verified(timeout: float = 90.0) -> bool:
    """Live end-to-end auth check: one minimal `-p` turn.

    `claude_authenticated()` only proves a credentials file EXISTS — stored
    tokens can be expired beyond refresh, revoked, or belong to a lapsed
    subscription, and the wizard used to treat that as signed-in, so the
    first chat died with "OAuth session expired and could not be refreshed".
    A short-expired access token is NOT such a case (the CLI refreshes
    lazily on use), so static inspection of expiresAt cannot distinguish
    working from dead credentials — only actually running the CLI can.

    Slow (seconds; up to `timeout` on a stalled network) — call from a
    worker thread."""
    claude = get_claude_executable()
    if claude is None:
        return False
    env = os.environ.copy()
    env.update(UPDATES_SHUT)
    # The assistant runner drops ANTHROPIC_API_KEY so the CLI bills the OAuth
    # subscription — the probe must test the same path, not a stray key.
    env.pop("ANTHROPIC_API_KEY", None)
    # Like every Claude Code spawn, it names what it may use: no tool, no
    # MCP server (not the user's own either), one turn — in the temp
    # directory, stdin closed.
    kwargs = {
        "capture_output": True, "text": True,
        "encoding": "utf-8", "errors": "replace",
        "timeout": timeout, "env": env,
        "stdin": subprocess.DEVNULL, "cwd": tempfile.gettempdir(),
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        result = subprocess.run(
            [str(claude), "-p", "ok", "--output-format", "json",
             "--tools", "", "--strict-mcp-config", "--mcp-config", '{"mcpServers": {}}',
             "--max-turns", "1"], **kwargs)
    except Exception as e:
        logger.debug(f"Claude auth probe failed to run: {e}")
        return False
    if result.returncode != 0:
        logger.info(f"Claude auth probe rc={result.returncode}: "
                    f"{(result.stderr or result.stdout or '').strip()[:200]}")
        return False
    try:
        out = json.loads(result.stdout.strip().splitlines()[-1])
        return not out.get("is_error", False)
    except (json.JSONDecodeError, IndexError):
        return True  # rc 0 with unparsable output — older CLI, trust the rc


def install_claude_runtime(progress_cb=None) -> Tuple[bool, str]:
    """Claude Code into its prefix at the release's pin: `npm ci` of the
    tree's package.json and lockfile (agent_login.install_pinned), its
    program run before it is kept — a broken install fails here, in the
    returned message, never at its first use.

    Long-running and network-dependent — call from a worker thread. The
    caller is responsible for verifying Node is present (use
    `detect_node_version()` first) and surfacing the returned message
    to the user on failure."""
    from desktop.agent_login import install_pinned
    npm = get_npm_executable()
    if npm is None:
        return False, "Node.js not found. Install Node 18+ first."
    if progress_cb:
        progress_cb("Installing Claude Code via npm...")
    ok, msg = install_pinned(npm, get_claude_prefix(), "claude-code")
    if not ok:
        return False, msg
    return True, "Claude Code installed"


# ---------------------------------------------------------------------------
# OpenAI Codex CLI — the second subscription agent; mirrors the Claude
# block above. Backend mirror: backend/codex_cli.py (keep in sync).
# ---------------------------------------------------------------------------

def get_codex_prefix() -> Path:
    """Per-user prefix where `npm install` puts Codex — sibling of
    claude-prefix."""
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return base / "Sautium" / "codex-prefix"


def get_codex_executable() -> Optional[Path]:
    """Prefer the native binary (skips the node shim hop); a shim is the
    fallback. The assistant prompt travels as an instructions file on disk,
    so codex's argv is its flags and the chat's message — under cmd.exe's
    8191-character cap through a shim. The JS shim `bin/codex.js` spawns
    the platform package's binary (agent_login.native_binary), which npm
    places HOISTED next to @openai/codex on local `--prefix` installs but
    NESTED inside it on global installs (measured both, 2026-08-23): every
    candidate node_modules dir is asked. Shim priority: the prefix's own
    node_modules/.bin (survives any future vendor-layout change) before
    whatever is on PATH."""
    prefix_nm = get_codex_prefix() / "node_modules"
    nm_candidates = [
        prefix_nm,                                          # local --prefix: hoisted
        prefix_nm / "@openai" / "codex" / "node_modules",   # nested variant
    ]
    shim_candidates: list = []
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


def detect_codex_cli() -> bool:
    """Check if the Codex CLI is available (bundled prefix or PATH)."""
    return get_codex_executable() is not None


def codex_authenticated() -> bool:
    """True iff codex says it is signed in — `codex login status`, exit 0
    (its words go to stderr) — on stored credentials ($CODEX_HOME/auth.json:
    ChatGPT OAuth or a stored API key), not an API key in the environment.
    The status reads presence more than validity (codex-cli 0.162 calls an
    auth.json of `{}` logged in), so codex_auth_verified stays the
    decisive check."""
    codex = get_codex_executable()
    if codex is None:
        return False
    env = os.environ.copy()
    env.update(UPDATES_SHUT)
    env.pop("OPENAI_API_KEY", None)
    env.pop("CODEX_API_KEY", None)
    kwargs = {"capture_output": True, "timeout": 30, "env": env}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        return subprocess.run([str(codex), "login", "status"], **kwargs).returncode == 0
    except (OSError, subprocess.TimeoutExpired) as e:
        logger.debug(f"codex login status gave no answer: {e}")
        return False


def codex_auth_verified(timeout: float = 90.0) -> bool:
    """Live end-to-end auth check: one minimal ephemeral exec turn.
    Same rationale as `claude_auth_verified` — auth.json can hold tokens
    revoked or expired beyond refresh, and only a real turn proves the
    account bills. No `-m`: the CLI's own default model is always a
    valid id, so the probe never rots when the catalog moves.

    Slow (seconds; up to `timeout` on a stalled network) — call from a
    worker thread."""
    codex = get_codex_executable()
    if codex is None:
        return False
    env = os.environ.copy()
    env.update(UPDATES_SHUT)
    # Mirror the runner: with auth.json present the env keys are dropped
    # so the probe tests the stored credential, not a stray API key.
    env.pop("OPENAI_API_KEY", None)
    env.pop("CODEX_API_KEY", None)
    kwargs = {
        "capture_output": True, "text": True,
        "encoding": "utf-8", "errors": "replace",
        "timeout": timeout, "env": env,
        "stdin": subprocess.DEVNULL,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        result = subprocess.run(
            [str(codex), "exec", "--json", "--ephemeral",
             "--cd", tempfile.gettempdir(),
             "--skip-git-repo-check", "--ignore-user-config",
             "-c", 'model_reasoning_effort="low"',
             # as every turn the runner spawns (codex_runner._base_flags)
             "-c", "analytics.enabled=false",
             "--", "Reply with exactly: ok"],
            **kwargs)
    except Exception as e:
        logger.debug(f"Codex auth probe failed to run: {e}")
        return False
    turn_completed = False
    for line in (result.stdout or "").splitlines():
        try:
            evt = json.loads(line)
        except json.JSONDecodeError:
            continue
        if evt.get("type") == "turn.completed":
            turn_completed = True
        elif evt.get("type") == "turn.failed":
            logger.info(
                "Codex auth probe turn.failed: "
                f"{((evt.get('error') or {}).get('message') or '')[:200]}")
            return False
    return turn_completed


def install_codex_runtime(progress_cb=None) -> Tuple[bool, str]:
    """Codex into its prefix at the release's pin (agent_login.install_pinned),
    its program run before it is kept. Long-running and network-dependent — call from a worker thread; caller
    verifies Node first (`detect_node_version()`)."""
    from desktop.agent_login import install_pinned
    npm = get_npm_executable()
    if npm is None:
        return False, "Node.js not found. Install Node 18+ first."
    if progress_cb:
        progress_cb("Installing Codex via npm...")
    ok, msg = install_pinned(npm, get_codex_prefix(), "codex")
    if not ok:
        return False, msg
    return True, "Codex installed"


def detect_gpu() -> Tuple[bool, Optional[str], Optional[float]]:
    """
    Detect GPU / AI accelerator.

    Checks NVIDIA CUDA first, then Apple Silicon (Metal / Neural Engine).

    Returns:
        (available, gpu_name, vram_gb_or_None)
    """
    # Try NVIDIA CUDA
    nvidia_smi = shutil.which("nvidia-smi")
    if nvidia_smi:
        try:
            result = subprocess.run(
                [nvidia_smi, "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
                capture_output=True,
                text=True,
                timeout=10,
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
            if result.returncode == 0 and result.stdout.strip():
                line = result.stdout.strip().split("\n")[0]
                parts = [p.strip() for p in line.split(",")]
                gpu_name = parts[0]
                vram_mb = float(parts[1])
                return True, gpu_name, round(vram_mb / 1024, 1)
        except Exception as e:
            logger.debug(f"nvidia-smi failed: {e}")

    # Apple Silicon (Metal + Neural Engine)
    if sys.platform == "darwin" and platform.machine() == "arm64":
        try:
            result = subprocess.run(
                ["sysctl", "-n", "machdep.cpu.brand_string"],
                capture_output=True, text=True, timeout=5,
            )
            chip_name = result.stdout.strip() if result.returncode == 0 else "Apple Silicon"
            # Get unified memory size
            result = subprocess.run(
                ["sysctl", "-n", "hw.memsize"],
                capture_output=True, text=True, timeout=5,
            )
            mem_gb = None
            if result.returncode == 0:
                mem_gb = round(int(result.stdout.strip()) / (1024 ** 3), 1)
            return True, f"{chip_name} (Metal)", mem_gb
        except Exception as e:
            logger.debug(f"Apple Silicon detection failed: {e}")
            return True, "Apple Silicon (Metal)", None

    return False, None, None


class HardwareProfile(NamedTuple):
    """The tier this machine lands in, in the terms the backend uses."""
    name: str            # full | standard | lite
    device: str          # cuda | mps | cpu
    accel_name: Optional[str]   # GPU / chip as reported, None without one
    accel_gb: float      # VRAM, or unified memory on Apple Silicon — GiB
    ram_gb: float        # GiB
    cores: int
    ml_available: bool   # PyTorch publishes wheels for this platform


# What a tier is called in front of the user: the public docs and the site
# say "Curator" for the top tier (docs/design/HARDWARE-TIERS.md § 5). The
# ids full/standard/lite stay — the backend, settings and profiles key on them.
PROFILE_DISPLAY_NAMES = {"full": "Curator", "standard": "Standard", "lite": "Lite"}


def detect_hardware_profile() -> HardwareProfile:
    """Resolve the hardware tier from the machine alone — by the rule the
    backend applies too (desktop/machine_tier.py; the wizard runs before the
    backend venv exists, so the rule lives where both can read it)."""
    gpu_available, accel_name, vram_gb = detect_gpu()
    apple_silicon = sys.platform == "darwin" and platform.machine() == "arm64"
    device = "mps" if apple_silicon else "cuda" if gpu_available else "cpu"
    from desktop.machine_tier import auto_tier, memory_limit_kib, usable_cores
    kib = memory_limit_kib()
    ram_gb = (kib * 1024 if kib is not None else psutil.virtual_memory().total) / 1024 ** 3
    cores = usable_cores()
    # Unified memory IS system RAM, and a CPU node works out of RAM anyway.
    accel_gb = vram_gb if device == "cuda" else ram_gb

    name = auto_tier(device, accel_gb, ram_gb)

    # PyTorch stopped at 2.2.2 for macOS x86_64 — service_manager skips the
    # ML stack there, so such a node runs torch-less whatever its tier.
    ml_available = not (sys.platform == "darwin" and platform.machine() == "x86_64")
    return HardwareProfile(name, device, accel_name, accel_gb, ram_gb, cores,
                           ml_available)


def find_available_port(preferred: int) -> int:
    """
    Find an available TCP port, starting with the preferred one.

    Returns the preferred port if available, otherwise finds the next free one.
    """
    for port in range(preferred, preferred + 100):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", port))
                return port
        except OSError:
            continue
    raise RuntimeError(f"No available port found near {preferred}")


def get_local_ip() -> str:
    """Get the local network IP address for LAN access.

    This asks the kernel which source address it would use to reach the
    internet, so it returns the default route's interface. Tailscale does not
    take the default route, which is why it never shows up here — see
    get_tailscale_ip()."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"


_TAILSCALE_BINARIES = (
    r"C:\Program Files\Tailscale\tailscale.exe",
    "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
    "/usr/local/bin/tailscale",
    "/usr/bin/tailscale",
    "tailscale",
)


_tailscale_cache: Tuple[float, Optional[str]] = (0.0, None)


def get_tailscale_ip() -> Optional[str]:
    """This node's Tailscale address, or None when Tailscale is not running.

    Asks the CLI rather than scanning interfaces, because the question is
    "is Tailscale up right now", not "is it installed" — and because an
    interface scan for 100.64/10 has a real false positive: a laptop tethered
    to a phone gets a carrier CGNAT address in exactly that range.

    Cached briefly: this spawns a process, and callers redraw on a timer."""
    global _tailscale_cache
    checked, cached = _tailscale_cache
    if time.monotonic() - checked < 60.0:
        return cached

    result = _probe_tailscale()
    _tailscale_cache = (time.monotonic(), result)
    return result


def _probe_tailscale() -> Optional[str]:
    for binary in _TAILSCALE_BINARIES:
        try:
            out = subprocess.run(
                [binary, "ip", "-4"], capture_output=True, text=True, timeout=5,
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if out.returncode != 0:
            continue                      # installed but logged out / down
        ip = out.stdout.strip().splitlines()[0].strip() if out.stdout.strip() else ""
        if ip:
            return ip
    return None


def generate_qr_image(url: str, size: int = 200):
    """
    Generate a QR code as a PIL Image.

    Returns:
        PIL.Image.Image or None if qrcode package unavailable
    """
    try:
        import qrcode
        from qrcode.constants import ERROR_CORRECT_M

        qr = qrcode.QRCode(
            version=1,
            error_correction=ERROR_CORRECT_M,
            box_size=8,
            border=2,
        )
        qr.add_data(url)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        return img.resize((size, size))
    except ImportError:
        logger.warning("qrcode package not installed")
        return None


def generate_qr_ctk(url: str, size: int = 200):
    """
    Generate a QR code as a CTkImage for use in customtkinter.

    Returns:
        CTkImage or None
    """
    pil_img = generate_qr_image(url, size)
    if pil_img is None:
        return None

    try:
        import customtkinter as ctk
        return ctk.CTkImage(light_image=pil_img, dark_image=pil_img, size=(size, size))
    except ImportError:
        return None


def check_port_in_use(port: int) -> bool:
    """Check if a TCP port is currently in use."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", port))
            return False
    except OSError:
        return True


def show_in_file_manager(path: Path) -> None:
    """The host's file manager on `path`: a folder opened (where the backups
    land), a file selected in the folder holding it — ready to drag into a
    mail or a chat (the support report)."""
    if path.is_dir():
        if sys.platform == "win32":
            os.startfile(str(path))                  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
    elif sys.platform == "win32":
        # One string, not a list: explorer parses its own command line, and
        # /select wants the quoted path glued to the comma.
        subprocess.Popen(f'explorer /select,"{path}"')
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path.parent)])


# ================================================================
# Idle-sleep inhibition (held while the node's services are up)
# ================================================================
# A suspended host is an offline node: playback stops mid-album, the DHT
# announces go stale, a CGNAT peer's wake subscription drops and nobody can
# reach it until someone wiggles the mouse. So the launcher holds off sleep
# for as long as it is actually running services.
#
# IDLE sleep only, and the display is left alone: a music node that keeps the
# monitor lit all night is a worse bug than the one being fixed. Deliberate
# sleep — lid, power button, Start menu — is untouched by both APIs, so the
# machine still obeys its owner.
_awake_release: Optional[threading.Event] = None
# Every backend that comes up asks (service_manager._backend_up) — the first
# start, a restart, the watchdog's, a late answer — from its own thread.
_awake_lock = threading.Lock()


def _windows_stay_awake(release: threading.Event) -> None:
    """SetThreadExecutionState is PER-THREAD and dies with the thread that set
    it, so this thread must outlive the hold — it parks here until released
    (and process exit releases it just as well)."""
    import ctypes
    ES_CONTINUOUS = 0x80000000
    ES_SYSTEM_REQUIRED = 0x00000001
    kernel32 = ctypes.windll.kernel32
    if not kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED):
        logger.warning("Could not inhibit sleep (SetThreadExecutionState failed)")
        return
    logger.info("Idle sleep inhibited while services run")
    release.wait()
    kernel32.SetThreadExecutionState(ES_CONTINUOUS)


def keep_awake(enabled: bool) -> None:
    """Hold (or drop) the idle-sleep inhibition. Idempotent — a second acquire
    is a no-op. Never fatal: a node that cannot inhibit sleep still works, it
    just sleeps."""
    with _awake_lock:
        _keep_awake(enabled)


def _keep_awake(enabled: bool) -> None:
    global _awake_release
    if enabled == (_awake_release is not None):
        return

    if not enabled:
        _awake_release.set()          # Windows thread wakes; macOS caffeinate exits
        _awake_release = None
        logger.info("Idle sleep inhibition released")
        return

    release = threading.Event()
    if sys.platform == "win32":
        threading.Thread(target=_windows_stay_awake, args=(release,),
                         name="stay-awake", daemon=True).start()
    elif sys.platform == "darwin":
        # -i (PreventUserIdleSystemSleep), NOT -s: macOS scopes -s to AC power,
        # and that scoping cannot be trusted — a charge limiter like AlDente
        # discharges the battery with the charger plugged in, at which point the
        # system reports battery power and the assertion silently stops
        # applying. An AC gate that fails towards "quietly does nothing" is
        # worse than no gate; -i matches what Windows does here anyway. A
        # laptop on real battery keeps its usual protection: closing the lid
        # sleeps regardless. -w ties the assertion to our pid, so it lifts even
        # if the launcher is killed outright.
        try:
            proc = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
        except OSError as e:
            logger.warning("Could not inhibit sleep (caffeinate): %s", e)
            return
        # Waited for once terminated: a child never waited for stays a zombie
        # until the launcher's next subprocess happens to reap it
        threading.Thread(target=lambda: (release.wait(), proc.terminate(), proc.wait()),
                         name="stay-awake", daemon=True).start()
        logger.info("Idle sleep inhibited while services run (caffeinate)")
    else:
        logger.debug("No idle-sleep inhibition on %s", sys.platform)
        return
    _awake_release = release


def watch_session_end(on_end) -> None:
    """Call `on_end` when Windows ends the session (log off, restart, shut
    down), before it goes on. Windows ends a session by terminating every
    process in it: the launcher's PostgreSQL got no signal and started the
    next time in crash recovery, which discards the statistics autovacuum
    schedules its work from. Tk surfaces only WM_QUERYENDSESSION, which
    another app can still veto; WM_ENDSESSION is final, and Windows waits
    for the reply, so `on_end` runs inside it — on this thread, never Tk's.
    No-op off Windows: macOS routes logout through ::tk::mac::Quit."""
    if sys.platform != "win32":
        return
    threading.Thread(target=_windows_session_window, args=(on_end,),
                     name="session-end", daemon=True).start()


def _windows_session_window(on_end) -> None:
    """A hidden top-level window and its message loop — a message-only
    window hears no session broadcast."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    LRESULT = ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT,
                                 wintypes.WPARAM, wintypes.LPARAM)

    class WNDCLASSW(ctypes.Structure):
        _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC),
                    ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                    ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                    ("hCursor", wintypes.HICON), ("hbrBackground", wintypes.HBRUSH),
                    ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]

    kernel32.GetModuleHandleW.argtypes = (wintypes.LPCWSTR,)
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE
    user32.DefWindowProcW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    user32.DefWindowProcW.restype = LRESULT
    user32.RegisterClassW.argtypes = (ctypes.POINTER(WNDCLASSW),)
    user32.RegisterClassW.restype = wintypes.ATOM
    user32.CreateWindowExW.argtypes = (wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                       wintypes.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                       ctypes.c_int, wintypes.HWND, wintypes.HMENU,
                                       wintypes.HINSTANCE, wintypes.LPVOID)
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.GetMessageW.argtypes = (ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                                   wintypes.UINT, wintypes.UINT)
    user32.GetMessageW.restype = wintypes.BOOL
    user32.DispatchMessageW.argtypes = (ctypes.POINTER(wintypes.MSG),)
    user32.DispatchMessageW.restype = LRESULT
    user32.ShutdownBlockReasonCreate.argtypes = (wintypes.HWND, wintypes.LPCWSTR)
    user32.ShutdownBlockReasonDestroy.argtypes = (wintypes.HWND,)

    WM_QUERYENDSESSION, WM_ENDSESSION = 0x0011, 0x0016

    def wndproc(hwnd, msg, wparam, lparam):
        if msg == WM_QUERYENDSESSION:
            # A window nobody sees is killed when it outlasts the grace
            # period, unless it gives a reason — then the "apps are still
            # running" screen names it and waits.
            user32.ShutdownBlockReasonCreate(hwnd, "Stopping the Sautium database")
            return 1
        if msg == WM_ENDSESSION:
            if wparam:
                logger.info("Windows ends the session: the launcher stops its services first")
                try:
                    on_end()
                except Exception:
                    # ctypes prints what escapes a callback to stderr, which
                    # the windowless launcher has not got.
                    logger.exception("Stopping for the end of the session failed")
            user32.ShutdownBlockReasonDestroy(hwnd)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    proc = WNDPROC(wndproc)
    klass = WNDCLASSW(lpfnWndProc=proc, hInstance=kernel32.GetModuleHandleW(None),
                      lpszClassName="SautiumSessionEnd")
    if not user32.RegisterClassW(ctypes.byref(klass)):
        logger.warning("Session-end watch unavailable: RegisterClassW failed (%d)",
                       ctypes.get_last_error())
        return
    hwnd = user32.CreateWindowExW(0, klass.lpszClassName, "Sautium", 0, 0, 0, 0, 0,
                                  None, None, klass.hInstance, None)
    if not hwnd:
        logger.warning("Session-end watch unavailable: CreateWindowExW failed (%d)",
                       ctypes.get_last_error())
        return
    message = wintypes.MSG()
    while user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
        user32.DispatchMessageW(ctypes.byref(message))


# The console handler Windows calls for as long as the process lives: a ctypes
# callback no reference holds is freed under it
_console_handler = None


def watch_signals(quit, stop_now) -> None:
    """The launcher told to end from outside, said in its log first: SIGTERM,
    SIGHUP and SIGINT on macOS and Linux (a kill, a closed terminal, Ctrl+C),
    heard on the main thread between Tk's events; on Windows the console's
    Ctrl+C, Ctrl+Break and close, when there is a console — a run from a
    terminal; the installed launcher has none — heard on the thread Windows
    calls in on. The first calls `quit` (the quit Quit makes); the same
    interrupt or termination again ends the process at once, the backend
    and PostgreSQL left to the next start to clear. A hangup never does: a
    closed terminal sends one twice — its shell's, then the kernel's as the
    shell exits, a tenth of a millisecond apart — and, like a stop's
    companion (systemd's SIGHUP beside its SIGTERM), it changes nothing
    while the launcher quits. A signal the launcher was started ignoring
    stays ignored — nohup's hangup, a shell's background job's interrupt —
    as CPython keeps an ignored SIGINT. The console's close, after which
    Windows ends the process within seconds, calls `stop_now` instead,
    which stops what must stop before it returns. Python's default ended
    the launcher on SIGTERM and SIGHUP without a word in launcher.log or a
    stop of what it had started (2026-10-18); a session's end is
    watch_session_end's."""
    seen: set = set()
    quitting = False

    def heard(what: str, again_ends: Optional[int]) -> None:
        """`again_ends`: the exit status the same one again ends the process
        with, None for a hangup."""
        nonlocal quitting
        if what in seen and again_ends is not None:
            logger.warning("%s again while the launcher quits: it ends now", what)
            os._exit(again_ends)
        if quitting:
            logger.info("%s while the launcher quits: it goes on quitting", what)
        else:
            quitting = True
            logger.info("%s: the launcher quits as Quit does", what)
            quit()
        # Once heard through: CPython runs a handler between any two
        # bytecodes, this one's too, and one run inside it is no repeat
        seen.add(what)

    if sys.platform == "win32":
        _windows_console_events(heard, stop_now)
        return
    import signal

    def handler(signum, frame) -> None:
        heard(signal.Signals(signum).name, None if signum == signal.SIGHUP else 128 + signum)
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        if signal.getsignal(sig) is not signal.SIG_IGN:
            signal.signal(sig, handler)


def _windows_console_events(heard, stop_now) -> None:
    """The console's events, when the launcher has a console: Ctrl+C and
    Ctrl+Break as a signal is heard, the close by `stop_now`; a log-off and a
    shutdown reach services only."""
    global _console_handler
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetConsoleWindow.restype = wintypes.HWND
    if not kernel32.GetConsoleWindow():
        return
    HANDLER = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)
    CTRL_C, CTRL_BREAK, CTRL_CLOSE = 0, 1, 2

    def handler(event):
        if event not in (CTRL_C, CTRL_BREAK, CTRL_CLOSE):
            return False
        try:
            if event == CTRL_CLOSE:
                logger.info("The console window closes: the launcher stops its services and ends")
                stop_now()
            else:
                heard("Ctrl+C" if event == CTRL_C else "Ctrl+Break", 1)
        except Exception:
            # ctypes prints what escapes a callback to stderr, of a console
            # that may be going
            logger.exception("Acting on the console's event %d failed", event)
        return True

    _console_handler = HANDLER(handler)
    kernel32.SetConsoleCtrlHandler.argtypes = (HANDLER, wintypes.BOOL)
    if not kernel32.SetConsoleCtrlHandler(_console_handler, True):
        logger.warning("Console events not watched: SetConsoleCtrlHandler failed (%d)",
                       ctypes.get_last_error())


PORT_ADVICE = "Close it, or choose another port in Settings & Tools."


def port_refusal(port: int, host: str) -> Optional[str]:
    """Why a server about to listen on `host`:`port` could not, None where it
    could: the bind it is about to make, made here."""
    with socket.socket() as probe:
        if sys.platform != "win32":
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)     # as asyncio's server
        try:
            probe.bind((host, port))
        except OSError as e:
            logger.error(f"Port {port} cannot be bound: {e!r}")
            if e.errno == errno.EADDRINUSE:
                return f"Port {port} is used by another program. {PORT_ADVICE}"
            return f"Port {port} cannot be used ({e.strerror}). Choose another port in Settings & Tools."
    return None
