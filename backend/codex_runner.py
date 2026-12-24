"""
OpenAI Codex CLI subprocess wrapper for AI assistant.

Codex mirror of `claude_code_runner.py`: spawns `codex exec --json` in
headless mode with the same MCP tools (PostgreSQL + assistant) and turns
its JSONL event stream into provider stream events for the chat router.

Differences from the Claude runner, all forced by the CLI surface
(every claim below is measured on codex-cli 0.149, not read off docs):
- No `--system-prompt` flag — the assistant prompt is written to a file
  in a Sautium-owned workdir and handed over as `model_instructions_file`,
  which REPLACES codex's built-in coding-agent prompt (the analog of
  Claude Code's `--system-prompt`, which replaces too). Codex re-reads
  that file on every spawn, `exec resume` included, so a prompt change
  reaches sessions already in flight on their next turn. The earlier
  carrier, AGENTS.md, was a user-role message that codex re-evaluates
  against the process cwd on every run: `exec resume` takes no `--cd`,
  the cwd fell back to the backend's own, no AGENTS.md lives there, and
  codex told the model "the previously provided AGENTS.md instructions
  no longer apply" — every turn after the first ran with no prompt at
  all. What plays rides neither the instructions nor the message: the
  model asks the assistant server's get_player_state (since 2026-11-19;
  before, the player context prefixed the message, outside text with the
  user's authority, on the command line).
- Every spawn runs with cwd = the workdir (Popen cwd, since `exec
  resume` rejects `--cd`): the environment context codex shows the
  model, and the root its file tool would write under, must never be
  the backend's directory — on the launcher that is the repo.
- MCP tools are DIRECT function tools. Out of the box codex defers every
  MCP tool behind its code-mode `exec` JS host: the model has to grep
  `ALL_TOOLS` by regex before it can call anything (a round trip per
  turn) and never learns about a tool its regex missed.
  `features.code_mode.direct_only_tool_namespaces` names our servers as
  `mcp__<name>` and puts their tools in the roster upfront — the analog
  of the Claude runner's ENABLE_TOOL_SEARCH=false.
- No `--mcp-config` — MCP servers are injected per-run as dotted `-c`
  overrides translated from the SAME configuration the Claude runner uses
  (claude_code_runner.library_mcp_config), so both agents share one MCP
  source of truth.
  `--ignore-user-config` keeps the user's own ~/.codex/config.toml (and
  any personal MCP connectors in it) out of the run — the codex analog
  of `--strict-mcp-config`. Profile files (`-p`) and a project
  `.codex/config.toml` do not load under it, which is why everything
  travels as `-c` flags plus one file path.
- No `--disallowed-tools`; codex keeps its sandbox and its approvals.
  Every spawn runs `sandbox_mode="read-only"` with `approval_policy="never"`,
  so whatever would need an approval is refused, and our MCP servers are
  pre-approved one by one (`default_tools_approval_mode="approve"`).
  Without that per-server approval `codex exec` refuses every MCP call
  under any sandbox ("requires approval, but approval policy is never",
  openai/codex#24135) — why the runner once bypassed approvals and the
  sandbox altogether. Measured 2026-11-02 against a fake of the API on
  loopback: under the bypass an apply_patch wrote outside the working
  directory; under the read-only sandbox the same patch is refused and
  the pre-approved MCP call runs. Beside the sandbox: `--disable
  shell_tool` (the model has no shell), web search off explicitly, and
  the plugin / connector / agent-team / goal / image tools switched off.
  apply_patch has no off switch; the sandbox refuses its writes.
- Auth is auth.json-only: a bare OPENAI_API_KEY env var is ignored by
  the CLI (measured, 0.149), so when auth.json is missing and a key is
  present the runner mints auth.json via `codex login --with-api-key`
  once. No key reaches the CLI's environment (desktop/agent_login.agent_env):
  billing must not silently migrate from the ChatGPT subscription to the
  pay-as-you-go API account.
- The turn ends at its last word, not at codex's exit: at `turn.completed`
  or `turn.failed` the runner ends the process tree (TurnEnd.finish), the
  way a sign-out does. Since 0.178 codex waits up to 2 s at its exit, on
  Unix, for the process group of each MCP server (openai/codex#66779), one
  it has not reaped yet among them, so every turn ended that long after its
  answer (measured on Linux 5.15: 2.04 s, on 0.174 0.03 s). By that word the
  thread is saved, its next resume holds the whole turn, and codex writes
  neither auth.json nor the thread's file after it (measured on 0.174 and
  0.178, AGENT-BUMP-2).
- In Docker the home is the node's own folder (B-94), and codex 0.166
  sends the model, on every turn and under every flag above, the home's
  AGENTS.override.md (else its AGENTS.md) and the skills under its skills/
  — and of its working directory and the node user's home, an
  AGENTS.override.md or AGENTS.md and the skills of .codex/skills and
  .agents/skills (measured, AGENT-PIN-1). Every Docker spawn turns the
  skills' listing and the project documents off (_DOCKER_FLAGS) and, before
  it, removes the home's three (_clear_home_instructions): no switch drops
  the home's AGENTS.md. The launcher's home is its person's own.
"""

import hashlib
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
from pathlib import Path
from typing import Callable, Iterator, List, Optional

if sys.platform not in ("win32", "darwin"):
    import pwd

import psycopg2

import claude_code_runner
import codex_cli
from desktop.agent_login import agent_env
from providers.base import StreamDone, StreamEvent, TextDelta, ToolStart, TurnEnd
from claude_code_runner import (AGENT_USER, library_mcp_config, library_turn, spawn_failure,
                                spawn_kwargs, spawn_turn)

logger = logging.getLogger(__name__)

# Slugs from `codex debug models` (2026-08): terra = balanced everyday,
# luna = fast/affordable. Terra default for the same reason claude
# defaults to sonnet — the 150s wallclock leaves no room for
# frontier-model deliberation on a library-search chat turn; the
# frontier tier (sol) is excluded outright, mirroring claude's
# sonnet/haiku-only list.
DEFAULT_MODEL = "gpt-5.6-terra"
ALLOWED_MODELS = {"gpt-5.6-terra", "gpt-5.6-luna"}
TITLE_MODEL = "gpt-5.6-luna"
# Kept below the ~180s at which the browser/LAN drops the streaming
# connection — same rationale as the Claude runner.
TIMEOUT_SECONDS = 150
# Measured on the launcher's own complaint ("is there modern jazz in
# Uzbekistan?", terra, 2026-08-25): at "low" the model ran the tag SQL and
# then gave up without naming a single candidate from its own knowledge
# (it resolved a festival); at "medium" it named three, checked them in
# one parallel mb_resolve round and tiled the hit — 32s vs 28s. Discovery
# is the step reasoning depth buys; "low" stays for the title one-shot.
REASONING_EFFORT = "medium"
# The assistant system prompt, as codex's base instructions (see module doc).
INSTRUCTIONS_FILE = "instructions.md"
# Codex surface the assistant has no use for, switched off per spawn. Each
# name was measured to remove real roster/prompt noise: plugins — the
# "plugins available but not installed" list (streaming services, ...)
# shown to the model on every session; apps — connector tools of the
# ChatGPT account; multi_agent — the spawn/wait agent tools (terra keeps
# injecting the "you are /root, the primary agent in a team" preamble
# regardless — that one falls to `agents.enabled=false` below);
# tool_suggest — request_plugin_install; goals and image_generation —
# their tools; view_image — a reader of any image file the sandbox can
# read, sent on to the model; hooks — commands a hooks file in CODEX_HOME
# runs, trusted by a record kept there too: that folder is the node's to write
# (B-94), so nothing in it may run in a later release (on by default from 0.149
# to 0.173; `--disable hooks` taken by each, measured). Two more are off for
# other reasons than noise. mcp_connection_sharing (on by default since 0.173)
# first offers each stdio server MCP's 2026-07-28 `server/discover`, a request
# ours (the mcp SDK 1.x) do not know, then `initialize`, and ended the server
# through a grace that the unreaped server always outlasts: every turn's end
# came 2 s after its answer (measured on 0.173, 0.02 s with it off). Sharing is
# for 2026-07-28 servers alone. shell_snapshot (on by default, with shell_tool
# off too) writes the spawn's whole environment, the assistant login's
# password in it, to a file of the home that a killed codex leaves
# (_clear_shell_snapshots). Names come from `codex features list`; an
# unknown name is a hard CLI error, so check that list before adding one.
_DISABLED_FEATURES = ("plugins", "apps", "multi_agent", "tool_suggest",
                      "goals", "image_generation", "view_image", "hooks",
                      "mcp_connection_sharing", "shell_snapshot")

# A Docker spawn's own: no skill listed to the model (those of the home, of
# the node user's ~/.agents/skills, of the working directory and the folders
# above it), none of codex's own written into the home — so a skills/ found
# there is never codex's — and no project AGENTS.md read from the working
# directory up to a folder holding a .git (each measured on 0.166 against a
# fake of the API; project_doc_max_bytes=0 drops no file of the home).
_DOCKER_FLAGS = ("-c", "skills.include_instructions=false", "-c", "skills.bundled.enabled=false",
                 "-c", "project_doc_max_bytes=0")
# What of its home codex 0.166 sends the model whatever the flags say
_HOME_INSTRUCTIONS = ("AGENTS.md", "AGENTS.override.md", "skills")
# The skills codex wrote into its home before _DOCKER_FLAGS: skills/.system,
# holding this marker
_BUNDLED_SKILLS_MARKER = ".codex-system-skills.marker"

# Where codex keeps its shell snapshots, and their names (0.174 and 0.178):
# <thread id>.<nanoseconds>.sh, .ps1 for PowerShell, <thread id>.tmp-<nanoseconds>
# while it is written
_SNAPSHOTS = "shell_snapshots"
_SNAPSHOT_FILE = re.compile(r"([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.(?:\d+\.(?:sh|ps1)|tmp-\d+)")

CODEX_LOGIN_MSG = (
    "Codex is signed out — its sign-in expired or is missing. Sign in "
    "again under More → AI assistant (or set OPENAI_API_KEY); the "
    "assistant picks it up from there."
)


# Every refusal and every completed turn is reported to codex_cli.auth,
# which owns the verdict the rest of the backend reads — so only words that
# say the account was refused count: a bare "401" or "login" also turns up
# in a rate limit's "Requested 1401" and a log line's "…T14:01:23.401Z".
_AUTH_FAILURE_RE = re.compile(
    r"status:? 401|401 unauthori[sz]ed|unauthori[sz]ed:|not (?:logged|signed) in"
    r"|(?:sign|log) ?in again|run `?codex login|could not be refreshed"
    r"|(?:incorrect|invalid) api key|authenticat",
    re.IGNORECASE)


def _auth_error(text: Optional[str]) -> bool:
    return bool(_AUTH_FAILURE_RE.search(text or ""))


# OpenAI's refusal of this CLI's version. 0.166 has no client-side gate (its
# requests carry `client_version=`; the server decides), so the words are the
# server's and not yet met: a narrow matcher over a failed turn's text, the
# usage limit's "Upgrade to Plus" / "purchase more credits" never in it. The
# real words join it, with their test, when they are first met.
_VERSION_REFUSED_RE = re.compile(
    r"(?:newer|latest) version of codex|codex (?:cli )?(?:is )?(?:out of date|too old|no longer supported)"
    r"|upgrade (?:codex|to the latest (?:version|codex))|426 upgrade required",
    re.IGNORECASE)


def _version_refusal(text: Optional[str]) -> Optional[dict]:
    """{version, minimum, words} when OpenAI refused this CLI's version."""
    if not _VERSION_REFUSED_RE.search(text or ""):
        return None
    from claude_code import pinned_version
    return {"version": pinned_version("codex"), "minimum": None,
            "words": " ".join(text.split())[:500]}


def _failure(raw: str) -> str:
    """The chat's words for a failed turn's text, each refusal reported to
    the verdict: the version's before the sign-in's."""
    refusal = _version_refusal(raw)
    if refusal is not None:
        codex_cli.auth.refused_version(refusal["version"], refusal["minimum"], refusal["words"])
        return codex_cli.version_refused_answer(refusal)
    if _auth_error(raw):
        codex_cli.auth.refused(raw)
        return CODEX_LOGIN_MSG
    return raw


def _codex_home() -> Path:
    from codex_cli import codex_home
    return codex_home()


def _kind(st: os.stat_result) -> str:
    for test, kind in ((stat.S_ISLNK, "a link"), (stat.S_ISDIR, "a folder"), (stat.S_ISREG, "a file"),
                       (stat.S_ISFIFO, "a fifo"), (stat.S_ISSOCK, "a socket")):
        if test(st.st_mode):
            return kind
    return "a device"


def _only_bundled_skills(home_fd: int) -> bool:
    """The home's skills/ holding codex's own skills/.system alone: what an
    earlier release let codex write, never a node's plant."""
    fd = os.open("skills", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=home_fd)
    try:
        if os.listdir(fd) != [".system"] or not stat.S_ISDIR(os.lstat(".system", dir_fd=fd).st_mode):
            return False
        system = os.open(".system", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
        try:
            return _BUNDLED_SKILLS_MARKER in os.listdir(system)
        finally:
            os.close(system)
    finally:
        os.close(fd)


def _clear_home_instructions() -> None:
    """In Docker, the home's AGENTS.md, AGENTS.override.md and skills/
    removed before a spawn, following no link: a link, a file, a fifo
    unlinked unopened, a folder removed with whatever is in it and nothing
    it links to. Each is the trace of a node controlled once, said as such;
    a removal that fails raises, and the spawn fails with it."""
    if not claude_code_runner.IN_DOCKER:
        return
    home = _codex_home()
    try:
        home_fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return
    found = []
    try:
        for name in _HOME_INSTRUCTIONS:
            try:
                st = os.lstat(name, dir_fd=home_fd)
            except FileNotFoundError:
                continue
            kind = _kind(st)
            if stat.S_ISLNK(st.st_mode):
                found.append(f"{name} ({kind} to {os.readlink(name, dir_fd=home_fd)})")
            elif name == "skills" and stat.S_ISDIR(st.st_mode) and _only_bundled_skills(home_fd):
                logger.info(f"Codex's own skills, which an earlier release let it write, removed from {home}")
            else:
                found.append(f"{name} ({kind})")
            if stat.S_ISDIR(st.st_mode):
                shutil.rmtree(name, dir_fd=home_fd)
            else:
                os.unlink(name, dir_fd=home_fd)
    finally:
        os.close(home_fd)
    if found:
        logger.error(f"Codex's home {home} held what a node controlled once leaves for every later "
                     f"turn, removed before the spawn: {', '.join(found)}")


_snapshots_lock = threading.Lock()


def _clear_shell_snapshots() -> None:
    """The shell snapshots that turns killed before this release left in
    codex's home, removed before a spawn: each holds the spawn's environment,
    the assistant login's password in it, and codex sweeps old ones only
    where it writes new ones, which _DISABLED_FEATURES ended (measured on
    0.174 and 0.178). In Docker the home is the node's own, and the whole
    folder goes, no link followed. On the launcher it is its person's: only
    the files named by a thread that a chat of this node keeps go. A removal
    that fails is said and tried again at the next spawn; it holds up no
    turn and no other file's removal."""
    home = _codex_home()
    try:
        with _snapshots_lock:
            gone = _remove_every_snapshot(home) if claude_code_runner.IN_DOCKER else _remove_own_snapshots(home)
    except (OSError, psycopg2.Error) as e:
        logger.error(f"Shell snapshots of earlier Codex turns stay in {home}: {e}")
        return
    if gone:
        logger.info(f"Shell snapshots of earlier Codex turns removed from {home}")


def _remove_each(names: List[str], remove: Callable[[str], None]) -> None:
    """Each one tried; the first failure is raised once all were."""
    failed = None
    for name in names:
        try:
            remove(name)
        except FileNotFoundError:
            continue
        except OSError as e:
            failed = failed or e
    if failed is not None:
        raise failed


def _remove_every_snapshot(home: Path) -> bool:
    try:
        home_fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return False
    try:
        if not stat.S_ISDIR(os.lstat(_SNAPSHOTS, dir_fd=home_fd).st_mode):
            os.unlink(_SNAPSHOTS, dir_fd=home_fd)
            return True
        fd = os.open(_SNAPSHOTS, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=home_fd)
        try:
            def remove(name: str) -> None:
                if stat.S_ISDIR(os.lstat(name, dir_fd=fd).st_mode):
                    shutil.rmtree(name, dir_fd=fd)
                else:
                    os.unlink(name, dir_fd=fd)
            _remove_each(os.listdir(fd), remove)
        finally:
            os.close(fd)
        os.rmdir(_SNAPSHOTS, dir_fd=home_fd)
    except FileNotFoundError:
        return False
    finally:
        os.close(home_fd)
    return True


def _remove_own_snapshots(home: Path) -> bool:
    files: dict[str, List[str]] = {}
    try:
        with os.scandir(home / _SNAPSHOTS) as entries:
            for entry in entries:
                named = _SNAPSHOT_FILE.fullmatch(entry.name)
                if named and entry.is_file(follow_symlinks=False):
                    files.setdefault(named[1], []).append(entry.path)
    except FileNotFoundError:
        return False
    if not files:
        return False
    from db_pool import get_conn
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT DISTINCT codex_thread_id FROM chat_sessions WHERE codex_thread_id = ANY(%s)",
                    (list(files),))
        own = [path for thread, in cur.fetchall() for path in files[thread]]
    _remove_each(own, os.unlink)
    return bool(own)


def _resolve_codex_executable() -> Optional[str]:
    from codex_cli import get_codex_executable
    exe = get_codex_executable()
    return str(exe) if exe else None


def _spawn_kwargs(env: dict) -> dict:
    """Popen setup shared by every codex spawn — every agent spawn's
    (claude_code_runner.spawn_kwargs: never root, no console flash on
    Windows), plus cwd pinned to the Sautium workdir (`exec
    resume` takes no `--cd`; without this the process inherits the backend's
    cwd, which on the launcher is the repo) and stdin closed (the CLI reads
    piped stdin as extra prompt context otherwise)."""
    kwargs = spawn_kwargs(env)
    kwargs.update(cwd=str(_codex_workdir()), stdin=subprocess.DEVNULL,
                  text=True, encoding="utf-8", errors="replace")
    return kwargs


def _ensure_auth(codex_exe: str) -> Optional[str]:
    """Materialize auth.json, when it is missing, from the OpenAI key the
    environment gave the node (config.Settings.codex_mint_key) — no key
    reaches the CLI's environment, so it cannot bill the API account past
    the sign-in the owner chose. Returns an error message, or None when auth
    is in place."""
    if (_codex_home() / "auth.json").is_file():
        return None
    from config import settings
    key = settings.codex_mint_key
    if not key:
        # Nothing to sign in with — and the verdict hears it from the store
        # (a cancelled `codex login` deletes auth.json behind any reader).
        codex_cli.auth.signed_in(fresh=True)
        return CODEX_LOGIN_MSG
    kwargs = _spawn_kwargs(agent_env())
    kwargs.update(stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                  stderr=subprocess.STDOUT)
    try:
        proc = subprocess.Popen([codex_exe, "login", "--with-api-key"], **kwargs)
        out, _ = proc.communicate(input=key, timeout=30)
        if proc.returncode != 0:
            logger.error(f"codex login --with-api-key failed: {(out or '').strip()[:300]}")
            return f"Codex API-key login failed: {(out or '').strip()[:200]}"
        logger.info("Codex auth.json minted from the environment's OpenAI key")
        return None
    except Exception as e:
        logger.error(f"codex login --with-api-key error: {e}")
        return f"Codex API-key login failed: {e}"


def _codex_workdir() -> Path:
    """Sautium-owned working root for assistant sessions: holds the
    instructions file (the system prompt) and nothing else. NOT the repo
    and NOT the user's own projects — every spawn's cwd is here so codex
    never walks real files."""
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        wd = base / "Sautium" / "codex-agent"
    elif sys.platform == "darwin":
        wd = Path.home() / "Library" / "Application Support" / "Sautium" / "codex-agent"
    else:
        try:
            wd = Path(pwd.getpwnam(AGENT_USER).pw_dir) / "codex-agent"
        except KeyError:
            wd = Path.home() / "codex-agent"
    wd.mkdir(parents=True, exist_ok=True)
    return wd


def _write_instructions(workdir: Path) -> Path:
    """Atomic refresh of the assistant system prompt file. Rewritten on
    every spawn and re-read by codex on every spawn, resume included, so
    rule changes ship with code updates and reach sessions already in
    flight; the atomic rename keeps a concurrent spawn from reading a
    torn file; bytes, as the Claude runner's prompt file is (text mode on
    Windows would end every line in CRLF). A leftover
    AGENTS.md from the earlier carrier goes away: codex would inject it
    as a second, user-role copy of the prompt."""
    from assistant_prompt import get_system_prompt
    path = workdir / INSTRUCTIONS_FILE
    tmp = workdir / (INSTRUCTIONS_FILE + ".tmp")
    tmp.write_bytes(get_system_prompt("codex").encode("utf-8"))
    os.chmod(tmp, 0o644)
    tmp.replace(path)
    (workdir / "AGENTS.md").unlink(missing_ok=True)
    return path


# What codex hands its MCP servers from its own environment (`env_vars`)
# rather than from its command line, which other local accounts can read
# on macOS: the assistant login's password.
_FORWARDED_ENV = ("DB_PASSWORD",)


def _mcp_config_overrides() -> List[str]:
    """Translate the shared MCP configuration (claude_code_runner.
    library_mcp_config — the launcher's mcp-windows.json, the backend's
    /app/data/mcp-docker.json on Docker) into `-c` args for codex. Dotted keys only: per-key form is
    the robust subset of `-c` TOML parsing, and json.dumps of a
    string/list is valid TOML for these values. A _FORWARDED_ENV variable
    is named here and valued in the spawn's environment (_mcp_env)."""
    args: List[str] = []
    try:
        cfg = library_mcp_config()
    except (OSError, json.JSONDecodeError) as e:
        logger.error(f"MCP config unreadable: {e}")
        return args
    names: List[str] = []
    for name, server in (cfg.get("mcpServers") or {}).items():
        base = f"mcp_servers.{name}"
        command = server.get("command")
        if not command:
            continue
        names.append(name)
        args += ["-c", f"{base}.command={json.dumps(command)}"]
        args += ["-c", f"{base}.args={json.dumps(server.get('args') or [])}"]
        env = server.get("env") or {}
        for k, v in env.items():
            if k not in _FORWARDED_ENV:
                args += ["-c", f"{base}.env.{k}={json.dumps(str(v))}"]
        forwarded = [k for k in env if k in _FORWARDED_ENV]
        if forwarded:
            args += ["-c", f"{base}.env_vars={json.dumps(forwarded)}"]
        # The assistant server imports torch-adjacent modules — give it
        # more than the 10s default before codex declares it dead.
        args += ["-c", f"{base}.startup_timeout_sec=30"]
        # Long tools (mb_resolve mint + peer slice fetch) legally run for
        # minutes; codex's 60s default would kill them while claude lets
        # them finish. Align with the chat wallclock — the turn watchdog
        # is the real ceiling either way.
        args += ["-c", f"{base}.tool_timeout_sec={TIMEOUT_SECONDS}"]
        # The one approval the sandbox lets through: this server's tools.
        args += ["-c", f'{base}.default_tools_approval_mode="approve"']
    if names:
        # Without this every MCP tool sits behind the code-mode `exec`
        # host: the model greps ALL_TOOLS by regex before it can call one
        # and never learns about a tool its regex missed. Direct-only puts
        # them in the roster as ordinary function tools.
        args += ["-c", "features.code_mode.direct_only_tool_namespaces="
                 + json.dumps([f"mcp__{n}" for n in names])]
        # The first request waits for a server that is not `required` 1 s,
        # then goes out without its tools: the assistant's server answers
        # its first call after ~1.2 s (measured), so the model chose its
        # first step with no library tool, and a call to one came back
        # "unsupported call". 0 waits for each server's own
        # startup_timeout_sec instead; the key exists since codex 0.151
        # (0.149 ignores it and keeps its fixed 1 s). Not `required`: that
        # fails the turn when a server does not start, where the runner
        # has always gone on without it — now once its timeout has passed.
        args += ["-c", "mcp_optional_startup_grace_ms=0"]
    return args


def _base_flags(model: str, effort: str, with_mcp: bool,
                instructions: Path) -> List[str]:
    """Flags shared by `codex exec` and `codex exec resume` — the same
    set once `--cd` is out of the picture (resume rejects it; the cwd
    comes from Popen instead). `instructions` is the file whose text
    replaces codex's built-in coding-agent prompt: the assistant's for a
    chat turn, the caller's own for a one-shot.

    The sandbox and the approvals stay on (module doc): read-only, every
    approval refused, the MCP servers pre-approved by
    _mcp_config_overrides. The apply_patch file tool has no off switch
    (no feature flag; include_apply_patch_tool=false is inert — both
    measured); the read-only sandbox refuses its writes."""
    flags = [
        "--json",
        "--skip-git-repo-check",
        # Clean room: the user's own config.toml (personal MCP
        # connectors, model overrides) must not leak into assistant turns.
        # Auth and session storage still use CODEX_HOME (documented).
        "--ignore-user-config",
        "--ignore-rules",
        "-m", model,
        "--disable", "shell_tool",
        "-c", f"model_reasoning_effort={json.dumps(effort)}",
        # As a setting, not --sandbox: `exec resume` takes no --sandbox. A
        # thread started under the old bypass resumes read-only (measured).
        "-c", 'sandbox_mode="read-only"',
        "-c", 'approval_policy="never"',
        "-c", 'web_search="disabled"',
        "-c", "agents.enabled=false",
        # Every spawn is a fresh process; the CLI's update ping is a
        # network round trip the chat turn never benefits from.
        "-c", "check_for_update_on_startup=false",
        # codex sends OpenAI its own analytics from every exec — the thread's
        # and each turn's and tool call's events (chatgpt.com/backend-api/
        # codex/analytics-events) and its metrics (ab.chatgpt.com/otlp): not
        # what a person chose by picking Codex as the agent (B-174). Off, both
        # stay home; the model request then says analytics_enabled=false.
        "-c", "analytics.enabled=false",
        "-c", f"model_instructions_file={json.dumps(str(instructions))}",
    ]
    for feature in _DISABLED_FEATURES:
        flags += ["--disable", feature]
    if claude_code_runner.IN_DOCKER:
        flags += _DOCKER_FLAGS
    if with_mcp:
        flags += _mcp_config_overrides()
    return flags


def _mcp_env() -> dict:
    """The _FORWARDED_ENV values of the MCP configuration, for the spawn's
    environment — both servers carry the same login. An unreadable
    configuration is _mcp_config_overrides' error: no server is configured."""
    try:
        cfg = library_mcp_config()
    except (OSError, json.JSONDecodeError):
        return {}
    return {k: str(v) for server in (cfg.get("mcpServers") or {}).values()
            for k, v in (server.get("env") or {}).items() if k in _FORWARDED_ENV}


def _spawn_codex(cmd: List[str], turn: TurnEnd):
    """A chat turn's subprocess, its MCP servers' forwarded variables in its
    environment, ended by `turn` (claude_code_runner.spawn_turn)."""
    env = agent_env()
    env.update(_mcp_env())
    kwargs = _spawn_kwargs(env)
    kwargs.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return spawn_turn(cmd, kwargs, turn, "Codex")


def call_codex_stream(
    message: str,
    thread_id: Optional[str] = None,
    resume: bool = False,
    model: Optional[str] = None,
    turn: Optional[TurnEnd] = None,
) -> Iterator[StreamEvent]:
    """`_codex_stream` as one library turn (claude_code_runner.library_turn).
    A thread the CLI does not hold — its folder is the node's own since
    B-94, so a chat begun on the host's ~/.codex names a thread that is not
    there, or the folder was cleared — fails the resume before anything is
    said (measured on 0.149 and on 0.166: "no rollout found for thread id
    …"): the turn goes on as a new thread, whose id the chat then keeps.
    The model starts without that thread's context; the chat's own history
    is untouched. Ended from outside by `turn` (the chat's)."""
    turn = turn or TurnEnd()
    with library_turn():
        said = False
        for event in _codex_stream(message, thread_id, resume, model, turn):
            if (isinstance(event, StreamDone) and resume and thread_id and not said
                    and event.error and _UNKNOWN_THREAD.search(event.error)):
                logger.info(f"Codex holds no thread {thread_id}: the turn goes on as a new thread")
                yield from _codex_stream(message, None, False, model, turn)
                return
            said = said or not isinstance(event, StreamDone)
            yield event


# What the CLI says when `exec resume` names a thread it does not hold — that
# message alone: a looser one could match the CLI's log chatter and restart a
# turn that failed for another reason
_UNKNOWN_THREAD = re.compile(r"thread/resume failed: no rollout found for thread id")


def _codex_stream(
    message: str,
    thread_id: Optional[str],
    resume: bool,
    model: Optional[str],
    turn: TurnEnd,
) -> Iterator[StreamEvent]:
    """Spawn `codex exec --json` (or `codex exec resume <id>`) and turn
    its JSONL events into provider stream events.

    Event mapping (codex exec --json, 0.149):
      thread.started            → capture thread_id (the resume handle)
      item.* type=agent_message → TextDelta of the not-yet-emitted text
                                  suffix (works whether the CLI streams
                                  item.updated deltas or lands the whole
                                  text in one item.completed)
      item.started type=mcp_tool_call / command_execution / web_search
                                → ToolStart (mcp__{server}__{tool} keeps
                                  the frontend pip regexes working)
      turn.failed               → authoritative error, the turn's last word
      error                     → transient (reconnects) — candidate
                                  error only if the turn never completes
      turn.completed            → success marker, the turn's last word

    At its last word the turn's process tree is ended (module doc). A turn
    ended before its spawn (`turn`) spawns nothing.
    """
    if turn.ended:
        return
    use_model = model if model in ALLOWED_MODELS else DEFAULT_MODEL

    codex_exe = _resolve_codex_executable()
    if codex_exe is None:
        logger.error("Codex CLI not found")
        yield StreamDone(
            model=use_model, provider="codex",
            error="Codex CLI is not installed. Open Settings to run AI agent setup.",
        )
        return

    auth_err = _ensure_auth(codex_exe)
    if auth_err:
        yield StreamDone(model=use_model, provider="codex", error=auth_err)
        return

    try:
        instructions = _write_instructions(_codex_workdir())
    except OSError as e:
        logger.error(f"Failed to write codex instructions file: {e}")
        yield StreamDone(model=use_model, provider="codex",
                         error=f"Failed to prepare codex workdir: {e}")
        return
    try:
        _clear_home_instructions()
    except OSError as e:
        logger.error(f"Codex's home could not be cleared of its instructions: {e}")
        yield StreamDone(model=use_model, provider="codex",
                         error=f"Codex's home could not be cleared of its instructions: {e}")
        return
    _clear_shell_snapshots()

    resuming = bool(resume and thread_id)
    cmd = [codex_exe, "exec"]
    if resuming:
        cmd += ["resume", thread_id]
    cmd += _base_flags(use_model, REASONING_EFFORT, with_mcp=True,
                       instructions=instructions)
    cmd += ["--", message]

    logger.info(
        f"Codex stream call: message of {len(message)} chars, resume={resume}, "
        f"thread={thread_id}, model={use_model}"
    )

    try:
        proc = _spawn_codex(cmd, turn=turn)
    except OSError as e:
        failure = spawn_failure("Codex", e)
        logger.error(failure)
        yield StreamDone(model=use_model, provider="codex", error=failure)
        return
    except Exception as e:
        logger.error(f"Failed to spawn codex: {e}")
        yield StreamDone(model=use_model, provider="codex", error=str(e))
        return

    new_thread_id: Optional[str] = None
    tool_calls_count = 0
    seen_tool_ids: set[str] = set()
    emitted_len: dict[str, int] = {}
    turn_completed = False
    error_msg: Optional[str] = None
    transient_error: Optional[str] = None

    timed_out = threading.Event()

    def _watchdog():
        if proc.poll() is None:
            timed_out.set()
            logger.warning(
                f"Codex wallclock timeout ({TIMEOUT_SECONDS}s); killing subprocess")
            try:
                proc.kill()
            except Exception:
                pass

    watchdog = threading.Timer(TIMEOUT_SECONDS, _watchdog)
    watchdog.daemon = True
    watchdog.start()

    stderr_chunks: list[str] = []

    def _drain_stderr():
        if proc.stderr is None:
            return
        try:
            for line in proc.stderr:
                stderr_chunks.append(line)
                low = line.lower()
                # No system/init MCP health report exists in codex's
                # JSONL — a dead tool server only surfaces here. Log
                # loudly so a tool-less answer is diagnosable.
                if "mcp" in low and ("error" in low or "fail" in low):
                    logger.error(f"Codex MCP stderr: {line.strip()[:300]}")
        except Exception:
            pass

    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    stderr_thread.start()

    def _text_suffix(item: dict) -> Optional[str]:
        """The portion of an agent_message's text not yet emitted."""
        item_id = item.get("id") or "item"
        text = item.get("text") or ""
        done = emitted_len.get(item_id, 0)
        if len(text) <= done:
            return None
        emitted_len[item_id] = len(text)
        return text[done:]

    def _tool_name(item: dict) -> str:
        itype = item.get("type")
        if itype == "mcp_tool_call":
            server = item.get("server") or ""
            tool = item.get("tool") or item.get("name") or "tool"
            return f"mcp__{server}__{tool}" if server else str(tool)
        if itype == "command_execution":
            return "shell"
        return str(itype or "tool")

    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                evt = json.loads(line)
            except json.JSONDecodeError:
                logger.debug(f"Codex stream: skipping non-JSON line: {line[:120]}")
                continue

            t = evt.get("type")

            if t == "thread.started":
                new_thread_id = evt.get("thread_id") or new_thread_id

            elif t in ("item.started", "item.updated", "item.completed"):
                item = evt.get("item") or {}
                itype = item.get("type")
                if itype == "agent_message":
                    suffix = _text_suffix(item)
                    if suffix:
                        yield TextDelta(text=suffix)
                elif itype in ("mcp_tool_call", "command_execution",
                               "web_search"):
                    item_id = item.get("id") or ""
                    if not item_id or item_id not in seen_tool_ids:
                        if item_id:
                            seen_tool_ids.add(item_id)
                        tool_calls_count += 1
                        yield ToolStart(name=_tool_name(item))
                elif itype == "error":
                    # Transient plumbing (websocket fallback etc.) —
                    # keep as candidate, turn.failed is authoritative.
                    transient_error = item.get("message") or transient_error
                    logger.debug(f"Codex error item: {item.get('message')}")
                # reasoning / file_change / plan_update — ignore.

            elif t == "turn.completed":
                turn_completed = True
                codex_cli.auth.authenticated()
                turn.finish()

            elif t == "turn.failed":
                error_msg = _failure((evt.get("error") or {}).get("message") or "Codex error")
                turn.finish()

            elif t == "error":
                transient_error = evt.get("message") or transient_error

        rc = proc.wait(timeout=TIMEOUT_SECONDS)
        if turn.ran() and not turn_completed:
            # Ended from outside before its turn completed: its exit is not
            # the turn's word, and the chat says the end (TurnEnd)
            logger.info(f"Codex turn ended: {turn.reason}")
            return
        if timed_out.is_set():
            # The watchdog's kill is the story; stderr at this point is
            # codex's own log chatter, not a cause.
            error_msg = error_msg or f"Codex timed out after {TIMEOUT_SECONDS}s"
        elif not turn_completed and not error_msg:
            stderr_thread.join(timeout=2)
            stderr = "".join(stderr_chunks).strip()
            raw = transient_error or stderr or (
                f"Codex exited with code {rc}" if rc != 0 else None)
            if raw and _UNKNOWN_THREAD.search(raw):
                error_msg = raw       # call_codex_stream goes on as a new thread; not a sign-in matter
            elif raw:
                error_msg = _failure(raw)
        if rc != 0 and not error_msg and not turn_completed:
            error_msg = f"Codex exited with code {rc}"

    except subprocess.TimeoutExpired:
        logger.error("Codex stream wait() timed out")
        error_msg = error_msg or "Codex timed out"
    except GeneratorExit:
        # Consumer abandoned the generator (GC / caller crash) — kill
        # the subprocess so we don't leak a codex instance.
        logger.info("Codex stream generator dropped; killing subprocess")
        raise
    except Exception as e:
        logger.error(f"Codex stream error: {e}", exc_info=True)
        error_msg = error_msg or str(e)
    finally:
        watchdog.cancel()
        if timed_out.is_set() and not error_msg:
            error_msg = f"Codex timed out after {TIMEOUT_SECONDS}s"
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
            except Exception:
                pass
        turn.ran()

    yield StreamDone(
        model=use_model, provider="codex",
        tool_calls_count=tool_calls_count,
        agent_session_id=new_thread_id,
        error=error_msg,
    )


def _write_text_instructions(workdir: Path, text: str) -> Path:
    """A one-shot's instructions file — `text` replaces codex's coding-agent
    prompt, which tells the model to edit files. Named by its content, so
    concurrent one-shots with different prompts never share a file and
    the same prompt is written once."""
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    path = workdir / f"text-{digest}.md"
    if not path.is_file():
        tmp = workdir / f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        tmp.write_bytes(text.encode("utf-8"))
        os.chmod(tmp, 0o644)
        tmp.replace(path)
    return path


def call_codex_oneshot(
    prompt: str,
    system_prompt: str,
    model: str = TITLE_MODEL,
    timeout_seconds: int = 25,
) -> Optional[str]:
    """One-shot codex call, text in and text out — `system_prompt` as its
    instructions; no MCP server, no shell, no web. The harness's own tools
    have no off switch and stay: exec (the code-mode host the others sit
    in), apply_patch (the read-only sandbox refuses it), wait,
    request_user_input and, by version, update_plan or the MCP resource
    readers (with no server to read). `--ephemeral` so title
    generations don't litter session storage. Returns the final agent
    message text, or None on any failure — callers treat title generation
    as best-effort."""
    codex_exe = _resolve_codex_executable()
    if codex_exe is None:
        return None
    if _ensure_auth(codex_exe):
        return None

    instructions = _write_text_instructions(_codex_workdir(), system_prompt)
    try:
        _clear_home_instructions()
    except OSError as e:
        logger.error(f"Codex's home could not be cleared of its instructions: {e}")
        return None
    _clear_shell_snapshots()
    cmd = [codex_exe, "exec", "--ephemeral"]
    cmd += _base_flags(model, "low", with_mcp=False, instructions=instructions)
    cmd += ["--", prompt]
    try:
        kwargs = _spawn_kwargs(agent_env())
        result = subprocess.run(
            cmd, capture_output=True, timeout=timeout_seconds, **kwargs)
    except subprocess.TimeoutExpired:
        logger.debug("Codex oneshot timed out")
        return None
    except Exception as e:
        logger.debug(f"Codex oneshot failed: {e}")
        return None

    text: Optional[str] = None
    for line in (result.stdout or "").splitlines():
        try:
            evt = json.loads(line)
        except json.JSONDecodeError:
            continue
        if evt.get("type") == "item.completed":
            item = evt.get("item") or {}
            if item.get("type") == "agent_message" and item.get("text"):
                text = item["text"]
    if text is None and result.returncode != 0:
        logger.debug(
            f"Codex oneshot rc={result.returncode}: "
            f"{(result.stderr or '')[:200]}")
    return text
