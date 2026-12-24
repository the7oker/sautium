"""A CLI agent's sign-in is the CLI's verdict, held once per agent
(backend/claude_code.py AgentAuth — `claude_code.auth`, `codex_cli.auth`):
the CLI's own status command reads its store — the file on Linux and
Windows, the Keychain on macOS, auth.json for Codex — and every call reports
itself refused or authenticated; a refusal outranks a store that still reads
"logged in", and a flip is an event the research drain, the notices channel,
the guidance trail and the AI screen wake on. On 2026-10-09 a credentials
file whose tokens Claude Code had blanked read as "signed in" by its
presence, gear research was refused every 15 minutes with nothing shown to
anyone, and the log said "unknown error" while the cause sat in stdout.

The CLIs are stand-in scripts answering in the shapes the real ones print:
`claude auth status`/`auth login`/`-p` as claude-code 2.1.278–2.1.295
(Windows, macOS and the Docker image), `codex login status`/`login`/`exec
--json` as codex-cli 0.162 (status exit 0/1 with the words on stderr). The
database tests run on the module's scratch database (conftest.scratch_dsn),
the connection pool pointed at it.
"""

import math
import os
import select
import signal
import stat
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import claude_code  # noqa: E402
import claude_code_runner as runner  # noqa: E402
import codex_cli  # noqa: E402
import codex_runner  # noqa: E402

REFUSAL = "Failed to authenticate: OAuth session expired and could not be refreshed"
CODEX_REFUSAL = ("unexpected status 401 Unauthorized: Your access token could not be "
                 "refreshed because your refresh token was already used. Please log "
                 "out and sign in again.")

FAKE_CLAUDE_BODY = r'''
import json, os, sys, time

args = sys.argv[1:]
with open(os.environ["FAKE_CLI_LOG"], "a", encoding="utf-8") as log:
    log.write(" ".join(args[:2]) + "\n")
# A sign-in a login run stored: the account it names
store = os.environ.get("FAKE_CLAUDE_STORE", "")

if args[:2] == ["auth", "status"]:
    if os.environ.get("FAKE_SILENT_UNTIL_STORED") and not os.path.exists(store):
        print("Unexpected token in JSON")
        sys.exit(1)
    logged_in = os.environ["FAKE_LOGGED_IN"] == "1" or os.path.exists(store)
    status = {"loggedIn": logged_in, "authMethod": "claude.ai" if logged_in else "none",
              "apiProvider": "firstParty"}
    if logged_in:
        email = os.environ.get("FAKE_EMAIL", "owner@example.com")
        if os.path.exists(store):
            with open(store, encoding="utf-8") as f:
                email = f.read()
        status.update(email=email, orgName="Owner's Organization", subscriptionType="max")
    print(json.dumps(status, indent=2))
    sys.exit(0 if logged_in else 1)

if os.environ["FAKE_CALL"] == "too_old":
    # 2.1.316's own refusal (its template, read in the binary): the words on
    # stderr always, the result event only where the host asks for one
    words = ("It looks like your version of Claude Code (2.1.316) needs an update.\n"
             "A newer version (2.1.320 or higher) is required to continue.\n\n"
             "To update, please run:\n    claude update\n\n"
             "This will ensure you have access to the latest features and improvements.")
    print("\n" + words + "\n", file=sys.stderr)
    if (os.environ.get("CLAUDE_CODE_STARTUP_FAILURE_RESULTS")
            and args[args.index("--output-format") + 1] == "stream-json"):
        print(json.dumps({"type": "result", "subtype": "error_during_execution", "is_error": True,
                          "session_id": "s-1", "errors": [words],
                          "startup_failure_reason": "cli_version_too_old"}))
    sys.exit(1)

if args[:2] == ["auth", "login"] and os.environ.get("FAKE_CLAUDE_LOGIN"):
    # Killed after it stored the account (or before storing anything)
    if os.environ["FAKE_CLAUDE_LOGIN"] == "store-then-hang":
        with open(store, "w", encoding="utf-8") as f:
            f.write(os.environ["FAKE_NEW_EMAIL"])
    print("If the browser didn't open, visit: https://claude.ai/oauth/authorize?code=true", flush=True)
    time.sleep(60)

if args[:2] == ["auth", "login"]:
    print("Opening browser to sign in...")
    print("If the browser didn't open, visit: https://claude.ai/oauth/authorize?code=true")
    print("Login successful.")
    sys.exit(0)

result = {
    "refused": {"is_error": True, "api_error_status": None,
                "result": "Failed to authenticate: OAuth session expired and could not be refreshed"},
    "not_logged_in": {"is_error": True, "api_error_status": None,
                      "result": "Not logged in · Please run /login"},
    "limit": {"is_error": True, "api_error_status": 429,
              "result": "Claude AI usage limit reached|1760000000"},
    "max_turns": {"is_error": True, "subtype": "error_max_turns"},
    "ok": {"is_error": False, "result": "ok"},
}[os.environ["FAKE_CALL"]]
result.setdefault("subtype", "success")
result.update(type="result", session_id="s-1")
if args[args.index("--output-format") + 1] == "stream-json":
    print(json.dumps({"type": "system", "subtype": "init", "session_id": "s-1",
                      "model": "claude-sonnet", "mcp_servers": [], "tools": []}))
print(json.dumps(result))
sys.exit(1 if result["is_error"] else 0)
'''

FAKE_CODEX_BODY = r'''
import json, os, sys, time

args = sys.argv[1:]
if args[:2] == ["login", "status"]:
    logged_in = os.environ["FAKE_CODEX_LOGGED_IN"] == "1"
    print("Logged in using ChatGPT" if logged_in else "Not logged in", file=sys.stderr)
    sys.exit(0 if logged_in else 1)

if args[:1] == ["login"]:
    # `codex login` deletes auth.json before it authorizes anything.
    auth = os.path.join(os.environ["CODEX_HOME"], "auth.json")
    if os.path.exists(auth):
        os.remove(auth)
    print("Follow these steps to sign in with ChatGPT using device code authorization:")
    print("1. Open this link in your browser and sign in to your account")
    print("   https://auth.openai.com/codex/device")
    print("2. Enter this one-time code (expires in 15 minutes)")
    if os.environ["FAKE_CODEX_LOGIN"] == "store-then-wait":
        # Killed after it stored the sign-in
        with open(auth, "w", encoding="utf-8") as f:
            f.write('{"auth_mode": "chatgpt"}')
    print("   ABCD-EFGHI", flush=True)
    if os.environ["FAKE_CODEX_LOGIN"] in ("wait", "store-then-wait"):
        time.sleep(60)
    with open(auth, "w", encoding="utf-8") as f:
        f.write("{}")
    print("Successfully logged in")
    sys.exit(0)

print(json.dumps({"type": "thread.started", "thread_id": "t-1"}))
if os.environ["FAKE_CODEX_CALL"] == "refused":
    print(json.dumps({"type": "turn.failed", "error": {"message": os.environ["FAKE_CODEX_REFUSAL"]}}))
    sys.exit(1)
print(json.dumps({"type": "item.completed",
                  "item": {"id": "i-1", "type": "agent_message", "text": "ok"}}))
print(json.dumps({"type": "turn.completed", "usage": {}}))
'''


def _script(path: Path, body: str) -> Path:
    path.write_text("#!" + sys.executable + "\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class _Asked:
    """What the stand-in Claude Code was asked, from its own log."""

    def __init__(self, log: Path):
        self.log = log

    def _lines(self):
        return self.log.read_text(encoding="utf-8").splitlines()

    def looks(self) -> int:
        return self._lines().count("auth status")

    def calls(self) -> int:
        return sum(1 for line in self._lines() if line.startswith("-p"))


@pytest.fixture
def cli(tmp_path, monkeypatch):
    """The stand-in Claude Code where every spawn looks for the real one, and
    a process that has not looked at its sign-in yet. Returns what the CLI
    was asked."""
    exe = _script(tmp_path / "claude", FAKE_CLAUDE_BODY)
    log = tmp_path / "calls.log"
    log.touch()
    from desktop import agent_login
    # what the stand-in is told, past the list every agent CLI starts with
    monkeypatch.setattr(agent_login, "_AGENT_ENV_FAMILIES", (*agent_login._AGENT_ENV_FAMILIES, "FAKE_"))
    monkeypatch.setenv("FAKE_CLI_LOG", str(log))
    monkeypatch.setenv("FAKE_LOGGED_IN", "1")
    monkeypatch.setenv("FAKE_CALL", "ok")
    monkeypatch.setattr(claude_code, "get_claude_executable", lambda: exe)
    monkeypatch.setattr(claude_code, "is_launcher_mode", lambda: False)
    monkeypatch.setattr(runner, "_resolve_claude_executable", lambda: str(exe))
    # The demotion to the container's `agent` account is the one part of the
    # spawn a test process cannot take; everything else is the runner's own.
    monkeypatch.setattr(runner, "spawn_kwargs", lambda env: {"env": env})
    monkeypatch.setattr(runner, "agent_workdir", lambda name: tmp_path)
    monkeypatch.setattr(claude_code, "auth",
                        claude_code.AgentAuth("Claude Code", claude_code._cli_status))
    monkeypatch.setattr(claude_code, "_signin", None)
    return _Asked(log)


@pytest.fixture
def codex(tmp_path, monkeypatch):
    """The stand-in Codex, its own CODEX_HOME holding an auth.json, and a
    process that has not looked at its sign-in yet. Returns the auth.json."""
    exe = _script(tmp_path / "codex", FAKE_CODEX_BODY)
    home = tmp_path / "codex-home"
    home.mkdir()
    auth_json = home / "auth.json"
    auth_json.write_text('{"auth_mode": "chatgpt"}', encoding="utf-8")
    workdir = tmp_path / "codex-agent"
    workdir.mkdir()
    from config import settings
    for key in ("openai_api_key", "codex_api_key"):
        monkeypatch.setattr(settings, key, None)
    # A private attribute is patched in pydantic's own dict: pytest 9.2's
    # setattr takes the old value from the instance __dict__, finds none
    # there, and its undo deletes the attribute for every later test
    monkeypatch.setitem(settings.__pydantic_private__, "_env_openai_api_key", None)
    monkeypatch.setenv("CODEX_HOME", str(home))
    from desktop import agent_login
    # what the stand-in is told, past the list every agent CLI starts with
    monkeypatch.setattr(agent_login, "_AGENT_ENV_FAMILIES", (*agent_login._AGENT_ENV_FAMILIES, "FAKE_"))
    monkeypatch.setenv("FAKE_CODEX_LOGGED_IN", "1")
    monkeypatch.setenv("FAKE_CODEX_CALL", "ok")
    monkeypatch.setenv("FAKE_CODEX_LOGIN", "ok")
    monkeypatch.setenv("FAKE_CODEX_REFUSAL", CODEX_REFUSAL)
    monkeypatch.setattr(codex_cli, "get_codex_executable", lambda: exe)
    monkeypatch.setattr(codex_cli, "is_launcher_mode", lambda: False)
    # As for Claude: everything but the demotion, and a workdir of the test's.
    monkeypatch.setattr(codex_runner, "_spawn_kwargs", lambda env: {
        "cwd": str(workdir), "stdin": subprocess.DEVNULL, "env": env,
        "text": True, "encoding": "utf-8", "errors": "replace"})
    monkeypatch.setattr(codex_runner, "_write_instructions",
                        lambda wd: wd / codex_runner.INSTRUCTIONS_FILE)
    monkeypatch.setattr(codex_runner, "_codex_workdir", lambda: workdir)
    monkeypatch.setattr(codex_cli, "auth", claude_code.AgentAuth("Codex", codex_cli._cli_status))
    monkeypatch.setattr(codex_cli, "_signin", None)
    return auth_json


@pytest.fixture
def cur(scratch_dsn, monkeypatch):
    import db_pool
    import psycopg2
    import psycopg2.pool
    pool = psycopg2.pool.ThreadedConnectionPool(1, 2, dsn=scratch_dsn)
    monkeypatch.setattr(db_pool, "_pool", pool)
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    with conn.cursor() as c:
        for table in ("gear_pair_notes", "gear_models", "gear_brands", "user_settings"):
            c.execute(f"DELETE FROM {table}")
        yield c
    conn.close()
    pool.closeall()


@pytest.fixture
def heard(scratch_dsn):
    """What the notices channel hears from the backend."""
    import psycopg2
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    with conn.cursor() as c:
        c.execute("LISTEN sautium_notices")

    def wakes(timeout=2.0):
        got = []
        while select.select([conn], [], [], timeout)[0]:
            conn.poll()
            got += [n.channel for n in conn.notifies]
            conn.notifies.clear()
            timeout = 0.2                         # drain what follows closely
        return got

    yield wakes
    conn.close()


def _queued_model(cur) -> str:
    brand, model = str(uuid.uuid4()), str(uuid.uuid4())
    cur.execute("INSERT INTO gear_brands (id, name) VALUES (%s, 'Meze')", (brand,))
    cur.execute("INSERT INTO gear_models (id, brand_id, model, category) "
                "VALUES (%s, %s, 'ARTA', 'headphones')", (model, brand))
    return model


def _research_state(cur, model: str) -> str:
    cur.execute("SELECT research_state::text FROM gear_models WHERE id = %s", (model,))
    return cur.fetchone()[0]


def _provider(cur, name: str) -> None:
    cur.execute("INSERT INTO user_settings (key, value) VALUES ('ai.provider', %s::jsonb)",
                (f'"{name}"',))


def _wait_for_exit(start) -> None:
    """Run `start(on_change)` and wait for the sign-in it starts to exit."""
    exited = threading.Event()

    def on_change(snap):
        if not snap["running"]:
            exited.set()

    start(on_change)
    assert exited.wait(30)


# ─── Claude Code ─────────────────────────────────────────────────────────────

def test_the_first_read_asks_the_cli_and_then_the_verdict_stands(cli, monkeypatch):
    monkeypatch.setenv("FAKE_LOGGED_IN", "0")     # the tokens blanked in place
    assert claude_code.auth.verdict() is None
    assert claude_code.get_state() == "not_authed"
    assert not claude_code.auth.signed_in()
    assert cli.looks() == 1                       # readers take the verdict

    monkeypatch.setenv("FAKE_LOGGED_IN", "1")     # a sign-in made in a terminal
    assert not claude_code.auth.signed_in()
    assert claude_code.get_state(fresh=True) == "ready"   # the AI screen's look
    assert cli.looks() == 2


def test_a_refusal_holds_until_a_call_or_a_look_says_otherwise(cli, monkeypatch):
    assert claude_code.auth.signed_in()

    monkeypatch.setenv("FAKE_CALL", "refused")
    res = runner.call_claude_code("hi", "system", tools=runner.TEXT)
    assert (res["answer"], res["is_error"]) == (runner.OAUTH_EXPIRED_MSG, True)
    v = claude_code.auth.verdict()
    assert (v["signed_in"], v["refused"], v["reason"]) == (False, True, REFUSAL)
    assert not claude_code.auth.signed_in()       # readers take the verdict

    # A sign-in made in a terminal: the AI screen's look sees it.
    assert claude_code.auth.signed_in(fresh=True)

    # Tokens left dead in place read "logged in" only until the next call.
    assert runner.call_claude_code("hi", "system", tools=runner.TEXT)["answer"] == runner.OAUTH_EXPIRED_MSG
    assert not claude_code.auth.signed_in()
    monkeypatch.setenv("FAKE_CALL", "ok")
    res = runner.call_claude_code("hi", "system", tools=runner.TEXT)
    assert (res["answer"], res["is_error"]) == ("ok", False)
    assert claude_code.auth.signed_in()


def test_a_look_that_a_call_overtook_does_not_apply():
    """The store a look read is older than a call that answered while the
    CLI was being asked: a sign-in completing under an open AI screen must
    not be undone by the screen's look."""
    asked, release = threading.Event(), threading.Event()

    def status():
        asked.set()
        release.wait(10)
        return {"signed_in": False, "account": None}   # what the store said before

    auth = claude_code.AgentAuth("Test", status)
    auth.authenticated()
    look = threading.Thread(target=auth.signed_in, kwargs={"fresh": True})
    look.start()
    assert asked.wait(10)
    auth.authenticated()                          # the sign-in lands meanwhile
    release.set()
    look.join(10)
    assert auth.signed_in()


def test_not_logged_in_is_a_refusal_too(cli, monkeypatch):
    assert claude_code.auth.signed_in()
    monkeypatch.setenv("FAKE_CALL", "not_logged_in")
    assert runner.call_claude_code("hi", "system", tools=runner.TEXT)["answer"] == runner.OAUTH_EXPIRED_MSG
    assert claude_code.auth.verdict()["reason"] == "Not logged in \u00b7 Please run /login"


def test_any_other_failure_says_why_and_leaves_the_sign_in_alone(cli, monkeypatch):
    assert claude_code.auth.signed_in()
    monkeypatch.setenv("FAKE_CALL", "limit")
    res = runner.call_claude_code("hi", "system", tools=runner.TEXT)
    assert res["answer"] == "Claude Code error: Claude AI usage limit reached|1760000000"
    assert res["is_error"]
    monkeypatch.setenv("FAKE_CALL", "max_turns")
    res = runner.call_claude_code("hi", "system", tools=runner.TEXT)
    assert res["answer"] == "Claude Code error: error_max_turns"   # not "unknown error"
    assert claude_code.auth.signed_in()


def test_the_stream_reports_a_refusal_like_the_one_shot(cli, monkeypatch):
    monkeypatch.setenv("FAKE_CALL", "refused")
    done = list(runner.call_claude_code_stream("hi", "system"))[-1]
    assert done.error == runner.OAUTH_EXPIRED_MSG
    assert claude_code.auth.verdict()["refused"]

    monkeypatch.setenv("FAKE_CALL", "ok")
    done = list(runner.call_claude_code_stream("hi", "system"))[-1]
    assert done.error is None
    assert claude_code.auth.signed_in()


def test_a_completed_sign_in_ends_the_episode_and_listeners_hear_flips_only(cli):
    flips = []
    claude_code.auth.on_change(flips.append)
    claude_code.auth.refused(REFUSAL)
    onset = claude_code.auth.verdict()["since"]
    claude_code.auth.refused("API Error: 401 Invalid authentication credentials")
    assert flips == [False]
    assert claude_code.auth.verdict()["since"] == onset       # one episode
    assert claude_code.auth.verdict()["reason"].startswith("API Error: 401")

    _wait_for_exit(lambda cb: claude_code.prepare_signin(cb)())
    assert flips == [False, True]
    assert claude_code.auth.signed_in()


def test_a_look_reads_whose_sign_in_it_is_and_a_switch_shows(cli, monkeypatch):
    """The account the CLI names is what makes "Switch account" visible: the
    look after a completed sign-in reads it, a lost sign-in drops it."""
    assert claude_code.auth.signed_in()
    assert claude_code.auth.verdict()["account"] == {"email": "owner@example.com", "plan": "max"}

    monkeypatch.setenv("FAKE_EMAIL", "partner@example.com")   # the other account
    looks = cli.looks()
    _wait_for_exit(lambda cb: claude_code.prepare_signin(cb)())
    # The store before the run (what a stopped run's end reads against,
    # B-455) and the look after it
    assert cli.looks() == looks + 2
    assert claude_code.auth.verdict()["account"]["email"] == "partner@example.com"

    claude_code.auth.refused(REFUSAL)
    assert claude_code.auth.verdict()["account"] is None


def test_a_signed_out_agent_stays_registered_and_the_registry_never_asks(cli, monkeypatch):
    """A CLI agent is registered when installed, env flag or not: signed out
    it answers with the sign-in instruction, instead of the chat falling
    through to another provider (and its bill). Building the registry — the
    async chat handlers do — spawns nothing, and happens once."""
    import providers
    from config import settings
    monkeypatch.setattr(settings, "claude_code_enabled", False)
    monkeypatch.setenv("FAKE_LOGGED_IN", "0")
    providers.reset()
    try:
        first = providers.get_provider("claude_code")
        assert first is not None
        providers.available_providers()
        assert providers.get_provider("claude_code") is first
        assert cli.looks() == 0
    finally:
        providers.reset()


def test_the_research_queue_waits_for_the_sign_in_and_wakes_on_it(cli, cur, heard, monkeypatch):
    import gear_research_worker as worker
    model = _queued_model(cur)
    claude_code.auth.on_change(worker._on_signin_change)
    monkeypatch.setattr(worker, "_worker_running", True)
    monkeypatch.setenv("FAKE_CALL", "refused")

    started = time.monotonic()
    worker._drain_queue()             # one refused call, then it parks — no timer
    assert time.monotonic() - started < 60
    assert _research_state(cur, model) == "queued"            # never 'failed'
    assert "sautium_notices" in heard()
    assert not claude_code.auth.signed_in()

    worker._drain_wake.clear()
    worker._drain_queue()             # a wake while signed out claims nothing
    assert _research_state(cur, model) == "queued"
    assert claude_code.auth.verdict()["refused"]

    claude_code.auth.authenticated()                          # a chat turn went through
    assert worker._drain_wake.is_set()


def test_a_node_whose_agent_is_the_api_researches_on_its_key(cli, cur, monkeypatch):
    """The image ships the CLI to every Docker node; an owner without a
    Claude subscription who chose the Anthropic API gets research on that
    key — never a queue waiting for a sign-in that will not come."""
    import gear_research_worker as worker
    from config import settings
    settings_router = pytest.importorskip("routers.settings")
    model = _queued_model(cur)
    _provider(cur, "anthropic")
    monkeypatch.setattr(settings, "anthropic_api_key", "test-key")
    monkeypatch.setenv("FAKE_LOGGED_IN", "0")
    billed = []
    monkeypatch.setattr(worker, "_call_anthropic_research",
                        lambda system, user: billed.append(1) or {"research_summary": "via the API"})
    monkeypatch.setattr(worker, "_worker_running", True)
    monkeypatch.setattr(worker, "PAUSE_BETWEEN_MODELS", 0)

    assert not claude_code.auth.signed_in()
    assert "claude_code.signed_out" not in {n["key"] for n in settings_router._notices_state()["items"]}
    worker._drain_queue()
    assert _research_state(cur, model) == "cached"
    assert (billed, cli.calls()) == ([1], 0)


def test_a_model_that_spends_its_turns_fails_instead_of_holding_the_queue(cli, cur, monkeypatch):
    """A failure that belongs to the model is not infrastructure: requeued
    it would come back first on every pass and hold every model behind it."""
    import gear_research_worker as worker
    model = _queued_model(cur)
    monkeypatch.setenv("FAKE_CALL", "max_turns")
    monkeypatch.setattr(worker, "_call_anthropic_research", lambda system, user: None)
    monkeypatch.setattr(worker, "_worker_running", True)
    monkeypatch.setattr(worker, "PAUSE_BETWEEN_MODELS", 0)

    started = time.monotonic()
    worker._drain_queue()
    assert time.monotonic() - started < 60                    # no 15-minute pause
    assert _research_state(cur, model) == "failed"


def test_the_signed_out_notice_names_what_waits_for_the_sign_in(cli, cur):
    settings_router = pytest.importorskip("routers.settings")

    def notice():
        return next((n for n in settings_router._notices_state()["items"]
                     if n["key"] == "claude_code.signed_out"), None)

    assert notice() is None                       # nothing has looked yet
    claude_code.auth.refused(REFUSAL)
    assert notice() is None                       # and nothing needs it

    _queued_model(cur)
    n = notice()
    assert (n["kind"], n["since"]) == ("error", claude_code.auth.verdict()["since"])
    assert n["data"] == {"waiting": 1, "assistant": False}

    _provider(cur, "claude_code")
    assert notice()["data"] == {"waiting": 1, "assistant": True}

    claude_code.auth.authenticated()
    assert notice() is None


# ─── Codex ───────────────────────────────────────────────────────────────────

def test_codex_reads_its_own_status_and_a_refused_turn_outranks_it(codex, monkeypatch):
    assert codex_cli.get_state() == "ready"       # `codex login status` exit 0

    monkeypatch.setenv("FAKE_CODEX_CALL", "refused")
    done = list(codex_runner.call_codex_stream("hi"))[-1]
    assert done.error == codex_runner.CODEX_LOGIN_MSG
    v = codex_cli.auth.verdict()
    assert (v["signed_in"], v["refused"], v["reason"]) == (False, True, CODEX_REFUSAL)
    assert codex_cli.get_state() == "not_authed"
    # The AI screen's look takes the store's word — it reads presence (0.162
    # calls `{}` logged in), so the next turn is what tells a dead file.
    assert codex_cli.get_state(fresh=True) == "ready"
    done = list(codex_runner.call_codex_stream("hi"))[-1]
    assert codex_cli.get_state() == "not_authed"

    monkeypatch.setenv("FAKE_CODEX_CALL", "ok")
    done = list(codex_runner.call_codex_stream("hi"))[-1]
    assert done.error is None
    assert codex_cli.get_state() == "ready"


THREAD, OTHER_THREAD = "01a2a842-3b34-7031-b205-dbb1a09ed9b1", "01a2a842-4c45-7142-8316-ecc2b1afeac2"


def _snapshots(auth_json, *names) -> Path:
    folder = auth_json.parent / "shell_snapshots"
    folder.mkdir(exist_ok=True)
    for name in names:
        (folder / name).write_text("declare -x DB_PASSWORD=", encoding="utf-8")
    return folder


@pytest.mark.parametrize("linked", [False, True], ids=["a folder", "a link"])
def test_a_docker_codex_spawn_takes_every_shell_snapshot_out_of_the_nodes_home(codex, monkeypatch, tmp_path, linked):
    """The home is the node's own: the folder goes whole, whoever's threads
    its files name, and what a link in it, or in its place, names stays."""
    monkeypatch.setattr(runner, "IN_DOCKER", True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "kept.sh").write_text("kept")
    if linked:
        (codex.parent / "shell_snapshots").symlink_to(outside)
    else:
        folder = _snapshots(codex, f"{THREAD}.1798119242550729533.sh", "anything")
        (folder / "link").symlink_to(outside)
        (folder / "below").mkdir()

    assert list(codex_runner.call_codex_stream("hi"))[-1].error is None

    assert not os.path.lexists(codex.parent / "shell_snapshots")
    assert codex.exists() and (outside / "kept.sh").read_text() == "kept"


def test_a_launcher_codex_spawn_takes_only_its_own_chats_shell_snapshots(codex, cur, monkeypatch):
    """The home is its person's: only a file named by a thread that a chat of
    this node keeps goes, a half-written one too — never another thread's,
    never what does not carry codex's own name for one."""
    monkeypatch.setattr(runner, "IN_DOCKER", False)
    own = [f"{THREAD}.1798119242550729533.sh", f"{THREAD}.1798119242550729534.ps1", f"{THREAD}.tmp-1798119242550729535"]
    others = [f"{OTHER_THREAD}.1798119242550729533.sh", f"{THREAD}.sh.txt", f"x{THREAD}.1.sh", f"{THREAD}"]
    folder = _snapshots(codex, *own, *others)
    (folder / f"{THREAD}.2.sh").mkdir()
    (folder / f"{THREAD}.3.sh").symlink_to(codex)
    kept = sorted([*others, f"{THREAD}.2.sh", f"{THREAD}.3.sh"])
    cur.execute("DELETE FROM chat_sessions")

    assert list(codex_runner.call_codex_stream("hi"))[-1].error is None
    assert sorted(os.listdir(folder)) == sorted([*own, *kept])          # no chat of the node's names it

    cur.execute("INSERT INTO chat_sessions (codex_thread_id) VALUES (%s), (%s), (NULL)", (THREAD, THREAD))
    for _ in range(2):
        assert codex_runner.call_codex_oneshot("Name it", "You write titles.") == "ok"
        assert sorted(os.listdir(folder)) == kept
    assert codex.exists()


@pytest.mark.parametrize("in_docker", [True, False])
def test_a_shell_snapshot_that_cannot_be_removed_is_said_and_holds_up_nothing_else(codex, cur, monkeypatch, caplog,
                                                                                  in_docker):
    """Not the turn, and not the removal of the files after it."""
    monkeypatch.setattr(runner, "IN_DOCKER", in_docker)
    folder = _snapshots(codex, *[f"{THREAD}.179811924255072953{n}.sh" for n in range(4)])
    cur.execute("DELETE FROM chat_sessions")
    cur.execute("INSERT INTO chat_sessions (codex_thread_id) VALUES (%s)", (THREAD,))

    unlink, stuck = os.unlink, []

    def held(path, **kwargs):
        name = os.path.basename(path)
        if not name.startswith(THREAD):
            return unlink(path, **kwargs)
        stuck[:] = stuck or [name]                      # the first one it comes to
        if name in stuck:
            raise PermissionError(13, "Permission denied")
        unlink(path, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(codex_runner.os, "unlink", held)
        assert list(codex_runner.call_codex_stream("hi"))[-1].error is None
    [said] = [r for r in caplog.records if "hell snapshots" in r.getMessage()]
    assert said.levelname == "ERROR" and str(codex.parent) in said.getMessage()
    assert stuck and os.listdir(folder) == stuck

    assert list(codex_runner.call_codex_stream("hi"))[-1].error is None         # the next spawn tries again
    assert not list(codex.parent.glob("shell_snapshots/*"))


def test_only_words_of_a_refused_account_count_as_a_codex_refusal():
    for refusal in (CODEX_REFUSAL, "Not logged in", "Incorrect API key provided: sk-***"):
        assert codex_runner._auth_error(refusal), refusal
    for other in ("Rate limit reached for gpt-5.6: Limit 30000, Used 28600, Requested 1401.",
                  "2026-10-09T14:01:23.401Z ERROR codex_core: stream disconnected",
                  "stream error: unexpected status 500 Internal Server Error"):
        assert not codex_runner._auth_error(other), other


def test_codex_without_auth_json_is_signed_in_only_with_a_key_to_mint_from(codex, monkeypatch):
    codex.unlink()
    assert codex_cli.get_state() == "not_authed"
    from config import settings
    monkeypatch.setattr(settings, "openai_api_key", "a key the web ui saved for the openai provider")
    assert codex_cli.get_state(fresh=True) == "not_authed"
    # the environment's
    monkeypatch.setitem(settings.__pydantic_private__, "_env_openai_api_key", "test-key")
    assert codex_cli.get_state(fresh=True) == "ready"


def test_a_cancelled_codex_login_reads_as_signed_out_at_once(codex, monkeypatch):
    """`codex login` deletes auth.json first: a sign-in abandoned halfway
    leaves the node signed out, and the verdict says so on its exit."""
    flips = []
    assert codex_cli.auth.signed_in()
    codex_cli.auth.on_change(flips.append)
    monkeypatch.setenv("FAKE_CODEX_LOGIN", "wait")

    exited = threading.Event()

    def on_change(snap):
        if snap["code"] and snap["running"]:
            codex_cli.cancel_signin()
        if not snap["running"]:
            exited.set()

    codex_cli.prepare_signin(on_change, device=True)()
    assert exited.wait(30)
    assert flips == [False]
    assert not codex.exists()

    monkeypatch.setenv("FAKE_CODEX_LOGIN", "ok")
    _wait_for_exit(lambda cb: codex_cli.prepare_signin(cb, device=True)())
    assert flips == [False, True]
    assert codex_cli.auth.signed_in()


def test_a_codex_sign_in_replaced_by_another_flow_leaves_the_verdict_alone(codex, monkeypatch):
    """Switching from the browser flow to a code cancels the first sign-in,
    whose exit says nothing about a store the second is rewriting."""
    monkeypatch.setattr(codex_cli, "is_launcher_mode", lambda: True)
    flips = []
    assert codex_cli.auth.signed_in()
    codex_cli.auth.on_change(flips.append)
    monkeypatch.setenv("FAKE_CODEX_LOGIN", "wait")
    first_shown, first_exited = threading.Event(), threading.Event()

    def first(snap):
        if snap["running"] and snap["url"]:
            first_shown.set()
        if not snap["running"]:
            first_exited.set()

    codex_cli.prepare_signin(first, device=False)()
    assert first_shown.wait(30)
    monkeypatch.setenv("FAKE_CODEX_LOGIN", "ok")
    _wait_for_exit(lambda cb: codex_cli.prepare_signin(cb, device=True)())
    assert first_exited.wait(30)
    assert flips == []                            # never "signed out" halfway
    assert codex_cli.auth.signed_in()


def _placeholder(tmp_path) -> Path:
    """Claude Code's bin/claude.exe as npm lays it, before the vendor's
    postinstall puts the platform's program in its place: shell text with
    no #!, which exec refuses (ENOEXEC)."""
    path = tmp_path / "claude.exe"
    path.write_text('echo "Error: claude native binary not installed." >&2\nexit 1\n')
    path.chmod(0o755)
    return path


@pytest.mark.skipif(sys.platform == "win32", reason="ENOEXEC of a script with no #! is POSIX's")
@pytest.mark.parametrize("agent", ["claude", "codex"])
@pytest.mark.parametrize("how, reason", [("placeholder", "Exec format error"),
                                         ("ended", "Illegal instruction")])
def test_a_program_that_cannot_run_here_is_said_never_read_as_signed_in(cli, codex, tmp_path, monkeypatch,
                                                                        agent, how, reason):
    """B-462: on the Mac launcher the found binary was the placeholder; the
    status look could not start it, which read as "no evidence against the
    sign-in" — the AI screen said ready, and every turn failed. So does a
    build the processor cannot run, which the system ends at its start
    (SIGILL; the answer's here, not a real crash, whose core would be
    captured). The look that cannot run the program is a state of its own;
    one that runs it ends that state."""
    module = claude_code if agent == "claude" else codex_cli
    found = "get_claude_executable" if agent == "claude" else "get_codex_executable"
    runnable = getattr(module, found)()
    if how == "placeholder":
        monkeypatch.setattr(module, found, lambda: _placeholder(tmp_path))
    else:
        run = subprocess.run
        monkeypatch.setattr(subprocess, "run", lambda cmd, **kwargs: subprocess.CompletedProcess(
            cmd, -signal.SIGILL, stdout="", stderr=""))
    assert module.get_state(fresh=True) == "cannot_run"
    assert module.auth.cannot_run()["reason"] == reason
    since = module.auth.cannot_run()["since"]
    assert module.get_state(fresh=True) == "cannot_run"
    assert module.auth.cannot_run()["since"] == since             # one episode, its onset kept

    if how == "placeholder":
        monkeypatch.setattr(module, found, lambda: runnable)
    else:
        monkeypatch.setattr(subprocess, "run", run)
    assert module.get_state(fresh=True) == "ready"
    assert module.auth.cannot_run() is None


def _stopped(start, cancel, shown) -> dict:
    """Start a sign-in, cancel it once `shown(snap)`, and return its end."""
    ended, exited = {}, threading.Event()

    def on_change(snap):
        if snap["running"] and shown(snap):
            threading.Thread(target=cancel).start()
        if not snap["running"]:
            ended.update(snap)
            exited.set()

    start(on_change)
    assert exited.wait(30)
    return ended


def test_a_codex_sign_in_stopped_after_it_stored_chatgpt_is_a_sign_in(codex, monkeypatch):
    """B-455: a kill that came after `codex login` stored its sign-in ends
    a run that signed the node in, and says so as a completion does — never
    "signed out" halfway (its exit observes the store)."""
    flips = []
    assert codex_cli.auth.signed_in()
    codex_cli.auth.on_change(flips.append)
    monkeypatch.setenv("FAKE_CODEX_LOGIN", "store-then-wait")

    ended = _stopped(lambda cb: codex_cli.prepare_signin(cb, device=True)(), codex_cli.cancel_signin,
                     lambda snap: snap["code"])
    assert ended["completed"] and ended["cancelled"] and ended["error"] is None
    assert flips == [] and codex_cli.auth.signed_in()
    assert codex_cli.codex_auth_method() == "chatgpt"


def test_a_codex_store_is_the_run_s_own_only_when_new_and_a_chatgpt_sign_in(codex):
    codex.write_text('{"auth_mode": "chatgpt"}', encoding="utf-8")
    written = codex.stat().st_mtime
    assert codex_cli.chatgpt_stored_since(written)
    # A file system of whole seconds stamps a write in the run's first second
    # before its start
    assert codex_cli.chatgpt_stored_since(math.floor(written) + 0.9)
    assert not codex_cli.chatgpt_stored_since(written + 1)
    codex.write_text('{"auth_mode": "apikey"}', encoding="utf-8")
    assert not codex_cli.chatgpt_stored_since(codex.stat().st_mtime)
    codex.unlink()
    assert not codex_cli.chatgpt_stored_since(0)


@pytest.mark.parametrize("before, login, new_email, signs_in", [
    ("0", "store-then-hang", "owner@example.com", True),     # signed out, then in
    ("1", "store-then-hang", "other@example.com", True),     # a switch of accounts
    ("1", "store-then-hang", "owner@example.com", False),    # the same account again: no change
    ("1", "hang", None, False),                              # stopped before it stored anything
    ("0", "hang", None, False),
    ("silent", "store-then-hang", "owner@example.com", True),  # nothing known before, signed in after
])
def test_a_claude_sign_in_stopped_is_one_only_when_the_store_changed(
        cli, tmp_path, monkeypatch, caplog, before, login, new_email, signs_in):
    """The store before the run is the CLI's own answer: the verdict reads
    "signed in" where a look had no answer, and a sign-in made from there
    would go unsaid — said instead, and the log says on what."""
    silent = before == "silent"
    if silent:
        monkeypatch.setenv("FAKE_SILENT_UNTIL_STORED", "1")
        before = "0"
    monkeypatch.setenv("FAKE_LOGGED_IN", before)
    monkeypatch.setenv("FAKE_CLAUDE_STORE", str(tmp_path / "stored-account"))
    monkeypatch.setenv("FAKE_CLAUDE_LOGIN", login)
    if new_email:
        monkeypatch.setenv("FAKE_NEW_EMAIL", new_email)

    ended = _stopped(lambda cb: claude_code.prepare_signin(cb)(), claude_code.cancel_signin,
                     lambda snap: snap["url"])
    assert ended["cancelled"] and ended["error"] is None
    assert ended["completed"] is signs_in
    assert ("the look before it gave no answer" in caplog.text) is silent
    assert claude_code.get_state() == ("ready" if before == "1" or signs_in else "not_authed")


def test_the_codex_notice_is_raised_only_while_the_assistant_runs_on_it(codex, cur):
    settings_router = pytest.importorskip("routers.settings")

    def keys():
        return {n["key"] for n in settings_router._notices_state()["items"]}

    codex_cli.auth.refused(CODEX_REFUSAL)
    assert "codex.signed_out" not in keys()
    _provider(cur, "codex")
    assert "codex.signed_out" in keys()
    codex_cli.auth.authenticated()
    assert "codex.signed_out" not in keys()


def test_the_launcher_wizard_asks_the_same_clis(cli, codex, monkeypatch):
    """desktop/utils — the wizard's one-shot check — reads what the backend's
    verdict reads: the CLIs' own status, not a store that merely exists."""
    utils = pytest.importorskip("desktop.utils")
    monkeypatch.setattr(utils, "get_claude_executable", lambda: cli.log.parent / "claude")
    monkeypatch.setattr(utils, "get_codex_executable", lambda: codex.parent.parent / "codex")
    monkeypatch.setenv("FAKE_LOGGED_IN", "0")
    assert not utils.claude_authenticated()
    monkeypatch.setenv("FAKE_LOGGED_IN", "1")
    assert utils.claude_authenticated()
    assert utils.codex_authenticated()
    monkeypatch.setenv("FAKE_CODEX_LOGGED_IN", "0")
    assert not utils.codex_authenticated()


# ─── the guidance trail ─────────────────────────────────────────────────────

def test_the_trail_leads_to_the_sign_in_while_an_agent_the_node_needs_is_out(
        cli, codex, cur, monkeypatch):
    settings_router = pytest.importorskip("routers.settings")
    monkeypatch.chdir(BACKEND)        # main mounts static/ relative to its directory
    import main
    # The analysis step of the trail probes the hardware; it is not this test's.
    monkeypatch.setitem(main._enrich_state, "running", True)

    def trail():
        return settings_router._guidance_state()["tasks"]

    _queued_model(cur)
    claude_code.auth.refused(REFUSAL)
    assert "ai_signin" in trail()                 # research waits for Claude
    claude_code.auth.authenticated()
    assert "ai_signin" not in trail()             # done is a state, not a visit

    _provider(cur, "codex")
    codex_cli.auth.refused(CODEX_REFUSAL)
    assert "ai_signin" in trail()                 # the assistant waits for Codex
    codex_cli.auth.authenticated()
    assert "ai_signin" not in trail()


# ─── A vendor's refusal of the version this release carries ─────────────────

CLAUDE_TOO_OLD = ("Claude Code would not start: Anthropic now asks for version 2.1.320 or newer, "
                  "and this Sautium carries 2.1.316. The next Sautium update brings a newer one.")


def test_a_refused_version_is_said_in_the_chat_and_ends_with_a_call_that_goes_through(cli, monkeypatch):
    assert claude_code.auth.signed_in()
    flips, refusals = [], []
    claude_code.auth.on_change(flips.append)
    claude_code.auth.on_version_refused(refusals.append)

    monkeypatch.setenv("FAKE_CALL", "too_old")
    res = runner.call_claude_code("hi", "system", tools=runner.TEXT)   # json: stderr's words
    assert (res["answer"], res["is_error"]) == (CLAUDE_TOO_OLD, True)
    r = claude_code.auth.version_refused()
    assert (r["version"], r["minimum"]) == ("2.1.316", "2.1.320")
    assert r["words"].startswith("It looks like your version of Claude Code (2.1.316) needs an update.")
    assert claude_code.get_state() == "version_refused"
    assert claude_code.auth.signed_in()           # never read as a sign-in matter
    assert not claude_code.auth.verdict()["refused"]

    done = list(runner.call_claude_code_stream("hi", "system"))[-1]  # stream-json: the result event
    assert done.error == CLAUDE_TOO_OLD
    assert claude_code.auth.version_refused()["since"] == r["since"]   # one episode
    assert len(refusals) == 1 and flips == [True]

    monkeypatch.setenv("FAKE_CALL", "ok")
    assert runner.call_claude_code("hi", "system", tools=runner.TEXT)["answer"] == "ok"
    assert claude_code.auth.version_refused() is None
    assert claude_code.get_state() == "ready"
    assert flips == [True, True]


def test_the_result_event_is_read_where_the_runner_asks_for_it(cli, monkeypatch):
    """The stream's refusal comes from the CLI's own result, which it writes
    only for a host that sets CLAUDE_CODE_STARTUP_FAILURE_RESULTS — the
    stderr fallback is not what decides here."""
    assert runner._claude_env()["CLAUDE_CODE_STARTUP_FAILURE_RESULTS"] == "1"
    evt = {"type": "result", "subtype": "error_during_execution", "is_error": True,
           "errors": ["refused"], "startup_failure_reason": "cli_version_too_old"}
    assert runner._version_refusal(evt) == {"version": claude_code.pinned_version("claude-code"),
                                            "minimum": None, "words": "refused"}
    assert runner._version_refusal({"is_error": True, "result": "Claude AI usage limit reached"}) is None
    assert runner._version_refusal(None, "API Error: 401 please update your credentials") is None


PASSES = {"PATH": "/usr/bin", "HOME": "/home/x", "LANG": "uk_UA.UTF-8", "LC_TIME": "de_DE.UTF-8", "TZ": "Europe/Kyiv",
          "SystemRoot": "C:/Windows", "ProgramFiles(x86)": "C:/Program Files (x86)", "APPDATA": "C:/Users/x",
          "https_proxy": "http://proxy:3128", "HTTPS_PROXY": "http://proxy:3128", "NO_PROXY": "localhost",
          "SSL_CERT_FILE": "/ca.pem", "NODE_EXTRA_CA_CERTS": "/ca.pem", "NODE_OPTIONS": "--use-system-ca",
          "CODEX_CA_CERTIFICATE": "/ca.pem", "CODEX_HOME": "/codex", "CLAUDE_CONFIG_DIR": "/claude",
          "CLAUDE_CODE_OAUTH_TOKEN": "of the sign-in", "ANTHROPIC_BASE_URL": "http://gateway",
          "ANTHROPIC_AUTH_TOKEN": "the gateway's", "XDG_CONFIG_HOME": "/config", "DO_NOT_TRACK": "1",
          "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/bus"}
STAYS = {"LOSSLESS_ACCOUNT_TOKEN": "a plugin's", "MY_PROVIDER_PASSWORD": "a plugin's", "POSTGRES_PASSWORD": "the node's",
         "OPENAI_API_KEY": "the owner's", "ANTHROPIC_API_KEY": "the owner's", "CODEX_API_KEY": "the owner's",
         "anthropic_api_key": "the owner's", "SAUTIUM_HOST_CHANNEL_KEY": "the node's", "AWS_SECRET_ACCESS_KEY": "x",
         "MUSIC_HOST_PATH": "/music"}


# The CLI's own metrics and error reports, off whatever the person's shell says (B-607 b)
ADDED = {"DISABLE_TELEMETRY": "1", "DISABLE_ERROR_REPORTING": "1"}


def test_an_agent_starts_with_a_listed_environment_and_no_credential_of_a_plugin(monkeypatch, tmp_path):
    """Both runners copied the whole environment: a provider plugin reads
    its account's credential from there, under a name of its own."""
    import codex_runner
    from desktop import agent_login
    from providers.base import TurnEnd
    for name in list(os.environ):
        monkeypatch.delenv(name)
    for name, value in {**PASSES, **STAYS}.items():
        monkeypatch.setenv(name, value)
    assert agent_login.agent_env() == {**PASSES, **ADDED}
    monkeypatch.setattr(runner, "agent_workdir", lambda name: tmp_path)
    monkeypatch.setattr(runner, "spawn_kwargs", lambda env: {"env": env})
    monkeypatch.setattr(codex_runner, "_spawn_kwargs", lambda env: {"env": env})
    monkeypatch.setattr(codex_runner, "library_mcp_config", lambda: {"mcpServers": {"assistant": {
        "env": {"DB_PASSWORD": "the assistant's", "DB_HOST": "db"}}}})
    spawned = []
    monkeypatch.setattr(codex_runner, "spawn_turn", lambda cmd, kwargs, turn, cli: spawned.append(kwargs["env"]))
    codex_runner._spawn_codex(["codex"], TurnEnd())
    assert spawned == [{**PASSES, **ADDED, "DB_PASSWORD": "the assistant's"}]
    claude = runner._claude_env()
    assert not set(STAYS) & set(claude) and {**PASSES, **ADDED}.items() <= claude.items()
    assert not set(ADDED) & set(os.environ)                 # this process's own is left as it was


def test_no_spawn_of_an_agent_takes_the_whole_environment():
    """npm's run alone keeps the person's settings of it: it installs, and
    runs no vendor script."""
    root = Path(runner.__file__).resolve().parent.parent
    whole = {f: (root / f).read_text(encoding="utf-8").count("os.environ.copy()") for f in (
        "backend/claude_code.py", "backend/claude_code_runner.py", "backend/codex_cli.py", "backend/codex_runner.py",
        "backend/agent_install.py", "desktop/wizard.py", "desktop/utils.py", "desktop/agent_login.py")}
    assert {f for f, n in whole.items() if n} == {"desktop/agent_login.py"} and whole["desktop/agent_login.py"] == 1


def test_every_spawn_of_either_cli_shuts_its_updates(monkeypatch):
    from desktop import agent_login
    for env in (runner.spawn_kwargs({})["env"], agent_login.native_popen_kwargs({})["env"]):
        assert (env["DISABLE_AUTOUPDATER"], env["DISABLE_UPDATES"]) == ("1", "1")


def test_research_waits_while_the_version_is_refused(cli, monkeypatch):
    import gear_research_worker as worker
    monkeypatch.setattr(worker, "_api_chosen", lambda: False)
    claude_code.auth.refused_version("2.1.316", "2.1.320", "needs an update")
    assert worker.waits_for_claude()
    with pytest.raises(worker.ResearchSignedOut, match="needs an update"):
        worker._research("system", "user")
    assert claude_code.auth.signed_in()


def _notice(settings_router, key):
    return next((n for n in settings_router._notices_state()["items"] if n["key"] == key), None)


def _events(cur, kind):
    cur.execute("SELECT detail FROM diag_events WHERE kind = %s ORDER BY id", (kind,))
    return [row[0] for row in cur.fetchall()]


def test_the_refusal_notice_and_its_support_event(cli, cur, heard):
    settings_router = pytest.importorskip("routers.settings")
    claude_code.auth.on_change(settings_router._claude_signin_changed)
    claude_code.auth.on_version_refused(settings_router._version_refused("claude"))
    cur.execute("DELETE FROM diag_events")

    claude_code.auth.refused(REFUSAL)                       # signed out first, then refused
    claude_code.auth.refused_version("2.1.316", "2.1.320", "needs an update")
    assert "sautium_notices" in heard()
    assert _notice(settings_router, "claude_code.version_refused") is None   # nothing needs it
    _provider(cur, "claude_code")
    n = _notice(settings_router, "claude_code.version_refused")
    assert (n["kind"], n["domain"], n["since"]) == ("error", "assistant",
                                                    claude_code.auth.version_refused()["since"])
    assert n["data"] == {"version": "2.1.316", "minimum": "2.1.320", "update": False}
    assert _notice(settings_router, "claude_code.signed_out") is None      # the refusal says it all
    assert _events(cur, "agent.version_refused") == [
        {"agent": "claude", "version": "2.1.316", "minimum": "2.1.320"}]   # content-free

    claude_code.auth.refused_version("2.1.316", "2.1.320", "again")      # the same onset
    assert len(_events(cur, "agent.version_refused")) == 1

    claude_code.auth.authenticated()
    assert "sautium_notices" in heard()
    assert _notice(settings_router, "claude_code.version_refused") is None


def test_no_support_event_while_diagnostics_are_off(cli, cur):
    settings_router = pytest.importorskip("routers.settings")
    claude_code.auth.on_version_refused(settings_router._version_refused("claude"))
    cur.execute("DELETE FROM diag_events")
    cur.execute("INSERT INTO user_settings (key, value) VALUES ('support.diagnostics_enabled', 'false')")
    claude_code.auth.refused_version("2.1.316", None, "needs an update")
    assert _events(cur, "agent.version_refused") == []


CODEX_TOO_OLD = "Your Codex CLI is out of date. Please upgrade to the latest version to continue."


def test_only_words_of_a_refused_version_count_as_codex_s_refusal():
    for refusal in (CODEX_TOO_OLD, "426 Upgrade Required", "A newer version of Codex is required",
                    "codex is no longer supported"):
        assert codex_runner._version_refusal(refusal), refusal
    for other in ("You've hit your usage limit. Upgrade to Plus to continue using Codex",
                  "You've hit your usage limit. Purchase more credits or try again later.",
                  CODEX_REFUSAL, "stream error: unexpected status 500 Internal Server Error"):
        assert codex_runner._version_refusal(other) is None, other


def test_a_codex_turn_refused_for_its_version_is_said_and_raises_its_notice(codex, cur, monkeypatch):
    settings_router = pytest.importorskip("routers.settings")
    monkeypatch.setenv("FAKE_CODEX_CALL", "refused")
    monkeypatch.setenv("FAKE_CODEX_REFUSAL", CODEX_TOO_OLD)
    done = list(codex_runner.call_codex_stream("hi"))[-1]
    pin = claude_code.pinned_version("codex")
    assert done.error == (f"Codex would not start: OpenAI no longer accepts version {pin}, the one this "
                          f"Sautium carries. The next Sautium update brings a newer one.")
    assert codex_cli.get_state() == "version_refused"
    assert codex_cli.auth.signed_in()
    assert _notice(settings_router, "codex.version_refused") is None
    _provider(cur, "codex")
    assert _notice(settings_router, "codex.version_refused")["data"] == {
        "version": pin, "minimum": None, "update": False}

    monkeypatch.setenv("FAKE_CODEX_CALL", "ok")
    assert list(codex_runner.call_codex_stream("hi"))[-1].error is None
    assert codex_cli.get_state() == "ready"
