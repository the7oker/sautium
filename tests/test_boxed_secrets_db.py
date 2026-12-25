"""B-93: every secret typed in the Web UI rides the credential box; and since
STEP-UP-PIN-1 §7 (the owner's decision of 2026-12-01) a paired browser is the
owner — the changes that act outside the node and outlast "Sign out
everywhere" ask for nothing more than the device token and are said instead
(routers/settings.report_change), while a change of who the node is still
takes the password or the host's code (routers/auth.vouch_identity). Through
the routes themselves, on a real PostgreSQL built from the migrations, the
password checked by a real (cheap) derivation at the signed door, and the
email flow through the REAL Worker code (tests/p2p/worker_harness.mjs in
serve mode):

- a submit with the box lands the value; the same body unboxed is refused and
  stores nothing, echoing nothing; a replayed box is refused;
- the AI key, the email, an invite link with rights or widened, and both
  agents' sign-ins land on a box with no password and no host's code, on an
  account with a password and on one without; change-identity still refuses
  both kinds without their word;
- each such change writes its report — what, when, the page's own `act`, the
  address only where the node sees the real one — counted until the owner
  has seen it; a link without rights and a narrowing are not said;
- the Codex device code leaves the state every browser reads in the clear;
- the ListenBrainz user token lands on the box alone, is said as a change
  of the account, and no route serves it back;
- a change a device holds open across Sign out › "All other devices" never
  runs: its token is asked again once its body is in (B-431); and each change
  that outlasts a sign-out asks it once more at its write, so one queued
  behind the node's busy threads past both checks is refused there too
  (AUTH-LOWS-2);
- what a token started ends with it: an agent's sign-in, the Last.fm flow
  (AUTH-LOWS-3), a chat turn, its CLI's whole process tree included (B-456);
  an invite is reserved under its token before the Worker mails it (B-457);
- no secret appears in a log line at any level."""

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import urllib.request
import uuid
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlparse, urlsplit

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")
nacl_signing = pytest.importorskip("nacl.signing")
pytest.importorskip("fastapi")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from nacl.public import Box, PrivateKey, PublicKey  # noqa: E402

import claude_code  # noqa: E402
import codex_cli  # noqa: E402
import db_pool  # noqa: E402
import device_auth  # noqa: E402
import p2p_identity  # noqa: E402
from config import settings  # noqa: E402
from desktop import node_identity  # noqa: E402
from routers import auth as auth_router  # noqa: E402
from routers import p2p  # noqa: E402
from routers import profile as profile_router  # noqa: E402
from routers import settings as settings_router  # noqa: E402
from test_agent_signin import codex  # noqa: E402,F401  (the stand-in Codex, a real sign-in driver)
from test_request_signing import SignedNow  # noqa: E402

HARNESS = Path(__file__).resolve().parent / "p2p" / "worker_harness.mjs"

PASSWORD = "the right one"
API_KEY = "sk-ant-b93-throwaway-" + os.urandom(8).hex()
CLAUDE_CODE = "b93-oauth-code-" + os.urandom(6).hex()
DEVICE_CODE = "B93X-" + os.urandom(2).hex().upper()
LB_TOKEN = "lbu1-" + os.urandom(16).hex()


# -- the box, as auth.js seals it ------------------------------------------

def _seal(client, payload):
    """A fresh handshake and `payload` sealed to it; `open(reply)` reads the
    sealed answer."""
    hs = client.get("/api/auth/handshake").json()
    key = PrivateKey.generate()
    box = Box(key, PublicKey(base64.b64decode(hs["eph"])))
    sealed = box.encrypt(json.dumps(payload).encode())
    b64 = lambda raw: base64.b64encode(raw).decode()  # noqa: E731
    envelope = {"eph": hs["eph"], "client": b64(bytes(key.public_key)),
                "nonce": b64(sealed.nonce), "box": b64(sealed.ciphertext)}

    def open_(response):
        env = response.json()
        said = json.loads(box.decrypt(base64.b64decode(env["box"]), base64.b64decode(env["nonce"])))
        said.pop("_pad")                     # the bucket's padding (device_auth.padded)
        return said
    return envelope, open_


def _send(client, method, path, payload):
    envelope, open_ = _seal(client, payload)
    r = client.request(method, path, json=envelope)
    return r, (open_(r) if r.status_code == 200 else None)


# -- the node ----------------------------------------------------------------

def _post(url, path, body):
    req = urllib.request.Request(url + path, method="POST", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        return json.loads(urllib.request.urlopen(req, timeout=10).read())
    except urllib.error.HTTPError as e:
        return {"status": e.code, **json.loads(e.read())}


@pytest.fixture(scope="module")
def worker():
    if shutil.which("node") is None:
        pytest.skip("node not installed")
    proc = subprocess.Popen(["node", str(HARNESS), os.urandom(32).hex(), "test-email-pepper", "--serve"],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    info = json.loads(proc.stdout.readline())
    yield info["url"]
    proc.terminate()
    proc.wait(10)


@pytest.fixture(params=["password", "anonymous"])
def node(request, scratch_dsn, tmp_path, monkeypatch, caplog):
    """The auth, settings and P2P routes over this module's database; an
    account "owner" — with the password PASSWORD, checked by its sign-in hash
    (Argon2 made cheap) at the signed door, or with none, its host's code its
    word — whose key is in place; a node_info.json in a tmp identity folder;
    no change reported yet; every log line kept at DEBUG. Every request
    reaches the routes as signed by the device token of now (SignedNow);
    `link_node` puts them behind the signing middleware itself."""
    url = urlparse(scratch_dsn)
    for key, value in dict(postgres_host=url.hostname, postgres_port=url.port, postgres_user=url.username,
                           postgres_password=url.password, postgres_db=url.path.lstrip("/")).items():
        monkeypatch.setattr(settings, key, value)
    db_pool.close_pool()
    with psycopg2.connect(scratch_dsn) as c, c.cursor() as cur:
        cur.execute("TRUNCATE invite_tokens CASCADE")
        cur.execute("DELETE FROM user_settings WHERE key LIKE 'ai.%%' OR key LIKE 'change.%%' "
                    "OR key LIKE 'listenbrainz.%%' OR key LIKE 'guidance.%%' OR key IN (%s, 'notice.seen')",
                    (device_auth.LOGIN_FAILURES_KEY,))
        cur.execute("UPDATE user_profile SET email_verified = FALSE WHERE id = 1")
        cur.execute("""INSERT INTO user_settings (key, value) VALUES ('ai.provider', '"anthropic"')""")
    # PUT /ai/key overlays the key on the process's settings, as a node does
    monkeypatch.setattr(settings, "anthropic_api_key", None)
    from desktop import node_identity
    pubkey = "ab" * 32
    anonymous = request.param == "anonymous"
    node_identity.write_account(tmp_path, {**node_identity.new_account("owner", PASSWORD, source="form",
                                                                       anonymous=anonymous),
                                           "pubkey": pubkey})
    monkeypatch.setattr(device_auth, "_expected_pubkey", lambda: pubkey)
    monkeypatch.setattr(device_auth, "_account_id_cache", None)     # this node's account, read at its first ask
    monkeypatch.setattr(device_auth, "_doors", {name: {"failures": 0, "shut_until": 0.0, "in_flight": 0}
                                              for name in ("login", "signed")})
    monkeypatch.setattr(device_auth, "_derive_in_flight", 0)
    monkeypatch.setattr(device_auth, "_pin", None)
    monkeypatch.setattr(device_auth, "_pin_prev", None)
    monkeypatch.setattr(settings_router, "_signin_started", {})
    monkeypatch.setattr(p2p_identity, "load_signing_key", lambda settings: None)
    monkeypatch.setattr(p2p, "_get_identity", lambda: None)
    device_auth._channels.clear()
    (tmp_path / "node_info.json").write_text(json.dumps({"email": "", "email_verified": False}))
    monkeypatch.setattr(settings, "p2p_identity_dir", str(tmp_path))
    caplog.set_level(logging.DEBUG)
    app = FastAPI()
    for module in (auth_router, settings_router, p2p, profile_router):
        app.include_router(module.router)
    app.add_middleware(SignedNow)
    client = TestClient(app)
    yield SimpleNamespace(client=client, dsn=scratch_dsn, dir=tmp_path, caplog=caplog, anonymous=anonymous)
    db_pool.close_pool()


def _setting(dsn, key):
    with psycopg2.connect(dsn) as c, c.cursor() as cur:
        cur.execute("SELECT value FROM user_settings WHERE key = %s", (key,))
        row = cur.fetchone()
        return row[0] if row else None


def _tokens(dsn):
    with psycopg2.connect(dsn) as c, c.cursor() as cur:
        cur.execute("""SELECT t.label, t.max_uses,
                              ARRAY(SELECT p2p_right::text FROM invite_token_rights r
                                    WHERE r.token_id = t.id ORDER BY 1)
                       FROM invite_tokens t ORDER BY t.created_at""")
        return cur.fetchall()


def _act(name):
    """What a report keeps of a page's `act`: its SHA-256 (report_change)."""
    return hashlib.sha256(name.encode()).hexdigest()


def _report(node, key):
    """The change `key`'s report as the notices channel serves it, or None."""
    items = [it for it in node.client.get("/api/settings/notices").json()["items"] if it["key"] == key]
    return items[0] if items else None


def _no_secret_in(node, *texts):
    for secret in (API_KEY, PASSWORD, CLAUDE_CODE, DEVICE_CODE, LB_TOKEN):
        assert secret not in node.caplog.text
        for text in texts:
            assert secret not in text


# -- the AI key ----------------------------------------------------------------

def test_the_key_lands_through_the_box_alone_and_comes_back_masked(node):
    """No password, no host's code: a paired browser is the owner."""
    r, answer = _send(node.client, "PUT", "/api/settings/ai/key", {"api_key": API_KEY, "act": "page-1"})
    assert r.status_code == 200
    assert _setting(node.dsn, "ai.api_key") == API_KEY
    assert answer["masked_key"].endswith(API_KEY[-4:]) and API_KEY not in json.dumps(answer)
    _no_secret_in(node, r.text)


def test_the_key_unboxed_is_refused_and_stores_nothing_echoing_nothing(node):
    r = node.client.put("/api/settings/ai/key", json={"api_key": API_KEY})
    assert r.status_code == 400 and r.headers["x-sautium-auth-error"] == "unboxed"
    assert _setting(node.dsn, "ai.api_key") is None
    _no_secret_in(node, r.text)


def test_a_replayed_box_is_refused(node):
    envelope, _ = _seal(node.client, {"api_key": API_KEY})
    assert node.client.put("/api/settings/ai/key", json=envelope).status_code == 200
    with psycopg2.connect(node.dsn) as c, c.cursor() as cur:
        cur.execute("DELETE FROM user_settings WHERE key LIKE 'ai.%%'")
    again = node.client.put("/api/settings/ai/key", json=envelope)
    assert again.status_code == 400 and again.headers["x-sautium-auth-error"] == "channel"
    assert _setting(node.dsn, "ai.api_key") is None


def test_a_key_set_is_said_until_seen_and_its_time_stands_on_the_ai_screen(node):
    _send(node.client, "PUT", "/api/settings/ai/key", {"api_key": API_KEY, "act": "page-1"})
    said = _report(node, "change.ai_key")
    assert said["report"] and said["domain"] == "assistant"
    assert said["data"]["act"] == _act("page-1") and said["data"]["provider"] == "anthropic"
    assert said["data"]["count"] == 1 and said["data"]["first"] == said["since"] == said["data"]["at"]
    assert node.client.get("/api/settings/ai").json()["key_changed_at"] == said["since"]
    with psycopg2.connect(node.dsn) as c, c.cursor() as cur:       # another provider's key holds now
        cur.execute("""UPDATE user_settings SET value = '"openai"' WHERE key = 'ai.provider'""")
    state = node.client.get("/api/settings/ai").json()
    assert state["masked_key"] and state["key_changed_at"] is None
    with psycopg2.connect(node.dsn) as c, c.cursor() as cur:
        cur.execute("""UPDATE user_settings SET value = '"anthropic"' WHERE key = 'ai.provider'""")
    _send(node.client, "PUT", "/api/settings/ai/key", {"api_key": API_KEY + "x", "act": "page-2"})
    again = _report(node, "change.ai_key")
    assert again["data"]["count"] == 2 and again["data"]["act"] == _act("page-2")
    assert again["data"]["first"] == said["since"] and again["since"] > said["since"]
    assert "page-2" not in json.dumps(again)            # a page reads no name it could send as its own
    # Seen on any of the person's pages: gone everywhere, and the next is news
    r = node.client.post("/api/settings/notices/change.ai_key/seen", json={"since": again["since"]})
    assert r.json()["seen"] is True and _report(node, "change.ai_key") is None
    _send(node.client, "PUT", "/api/settings/ai/key", {"api_key": API_KEY, "act": "page-3"})
    news = _report(node, "change.ai_key")
    assert news["data"]["count"] == 1 and news["data"]["first"] == news["since"] > again["since"]
    _no_secret_in(node, json.dumps(news))


def test_the_address_is_said_only_where_the_node_sees_the_real_one(monkeypatch):
    """A launcher or a host-networked container sees the device; behind a
    Docker bridge every request is the gateway's, and a front on this machine
    is loopback — neither is said."""
    import claude_code_runner

    def asking(host):
        return SimpleNamespace(client=SimpleNamespace(host=host))
    monkeypatch.setattr(claude_code_runner, "IN_DOCKER", False)
    assert settings_router._said_address(asking("192.0.2.47")) == "192.0.2.47"
    assert settings_router._said_address(asking("100.101.102.103")) == "100.101.102.103"
    for host in ("127.0.0.1", "::1", "testclient"):
        assert settings_router._said_address(asking(host)) is None
    assert settings_router._said_address(None) is None
    monkeypatch.setattr(claude_code_runner, "IN_DOCKER", True)
    monkeypatch.setattr(settings, "sautium_host_network", False)
    assert settings_router._said_address(asking("172.18.0.1")) is None
    monkeypatch.setattr(settings, "sautium_host_network", True)
    assert settings_router._said_address(asking("192.0.2.47")) == "192.0.2.47"


def test_the_report_carries_the_address_it_was_given(node, monkeypatch):
    monkeypatch.setattr(settings_router, "_said_address", lambda request: "192.0.2.47")
    _send(node.client, "PUT", "/api/settings/ai/key", {"api_key": API_KEY})
    assert _report(node, "change.ai_key")["data"]["address"] == "192.0.2.47"


@pytest.mark.parametrize("method,path", [
    ("PUT", "/api/settings/ai/key"), ("POST", "/api/settings/ai/claude/signin"),
    ("POST", "/api/settings/ai/claude/signin/code"), ("POST", "/api/settings/ai/codex/signin"),
    ("POST", "/api/settings/ai/codex/signin/code"), ("PUT", "/api/p2p/account/email"),
    ("POST", "/api/p2p/email/send-code"), ("POST", "/api/p2p/email/verify-code"),
    ("POST", "/api/p2p/tokens"), ("PATCH", "/api/p2p/tokens/00000000-0000-0000-0000-000000000000"),
    ("POST", "/api/p2p/friends/add"), ("POST", "/api/auth/change-identity"),
    ("PUT", "/api/profile/listenbrainz"),
])
def test_every_boxed_route_refuses_the_plain_body_before_reading_it(node, method, path):
    r = node.client.request(method, path, json={"code": CLAUDE_CODE, "api_key": API_KEY, "password": PASSWORD,
                                                "token": LB_TOKEN})
    assert r.status_code == 400 and r.headers["x-sautium-auth-error"] == "unboxed"
    _no_secret_in(node, r.text)


# -- ListenBrainz ---------------------------------------------------------------

@pytest.fixture
def listenbrainz(monkeypatch):
    """ListenBrainz validating LB_TOKEN as "Listener" and no other; the
    import's and the outbox's starts recorded, nothing run."""
    import listenbrainz_api
    import listenbrainz_history
    import listenbrainz_submit
    import listenbrainz_auth
    said = SimpleNamespace(starts=[], wakes=0)
    monkeypatch.setattr(listenbrainz_auth, "_held", False)
    monkeypatch.setattr(listenbrainz_api, "validate_token", lambda t: "Listener" if t == LB_TOKEN else None)
    monkeypatch.setattr(listenbrainz_history, "start", lambda reason: said.starts.append(reason) or True)
    monkeypatch.setattr(listenbrainz_history, "stop", lambda: None)

    def wake():
        said.wakes += 1
    monkeypatch.setattr(listenbrainz_submit, "wake", wake)
    return said


def test_a_listenbrainz_connection_and_its_end_wake_the_guidance_trail(node, listenbrainz):
    """The trail to the listening accounts (routers.settings._guidance_state)
    reads the account: both changes are said on sautium_notices, one of the
    words it is computed again at, and the end leaves the trail retired — it
    was made at the block the trail leads to."""
    conn = psycopg2.connect(node.dsn)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute("LISTEN sautium_notices")

            def said() -> bool:
                cur.execute("SELECT 1")
                heard = bool(conn.notifies)
                conn.notifies.clear()
                return heard
            _send(node.client, "PUT", "/api/profile/listenbrainz", {"token": LB_TOKEN})
            assert said() and _setting(node.dsn, "guidance.listening_accounts_seen") is None
            node.client.delete("/api/profile/listenbrainz")
            assert said() and _setting(node.dsn, "guidance.listening_accounts_seen") is True
    finally:
        conn.close()


def test_the_listenbrainz_token_lands_on_the_box_alone_is_said_and_never_served(node, listenbrainz):
    r, answer = _send(node.client, "PUT", "/api/profile/listenbrainz",
                      {"token": LB_TOKEN, "submit": True, "act": "page-1"})
    assert r.status_code == 200
    assert _setting(node.dsn, "listenbrainz.token") == LB_TOKEN
    assert (answer["connected"], answer["user"], answer["submit"]) == (True, "Listener", True)
    assert listenbrainz.starts == ["connected"] and listenbrainz.wakes == 1
    said = _report(node, "change.listenbrainz")
    assert said["report"] and said["domain"] == "account" and said["data"]["act"] == _act("page-1")
    assert (said["data"]["change"], said["data"]["user"]) == ("connected", "Listener")
    state = node.client.get("/api/profile/listenbrainz")
    assert state.json()["user"] == "Listener"
    off = node.client.delete("/api/profile/listenbrainz", params={"act": "page-1"})
    assert off.json()["connected"] is False and _setting(node.dsn, "listenbrainz.token") is None
    assert _report(node, "change.listenbrainz")["data"]["change"] == "disconnected"
    _no_secret_in(node, r.text, json.dumps(answer), state.text, off.text, json.dumps(said))


def test_a_token_no_header_can_carry_is_refused_at_the_door(node, listenbrainz, monkeypatch):
    import listenbrainz_api
    asked = []
    monkeypatch.setattr(listenbrainz_api, "validate_token", lambda t: asked.append(t) or "Listener")
    for bad in ("two words", "zero\u200bwidth", "   "):
        r, _ = _send(node.client, "PUT", "/api/profile/listenbrainz", {"token": bad})
        assert r.status_code == 422, bad
    assert asked == [] and _setting(node.dsn, "listenbrainz.token") is None and listenbrainz.starts == []


def test_a_token_listenbrainz_refuses_stores_nothing_and_says_nothing(node, listenbrainz):
    r, _ = _send(node.client, "PUT", "/api/profile/listenbrainz", {"token": LB_TOKEN + "x"})
    assert r.status_code == 422
    assert _setting(node.dsn, "listenbrainz.token") is None and _report(node, "change.listenbrainz") is None
    assert listenbrainz.starts == []
    _no_secret_in(node, r.text)


def test_the_submit_switch_needs_an_account_listenbrainz_accepts(node, listenbrainz):
    assert node.client.put("/api/profile/listenbrainz/submit", json={"enabled": True}).status_code == 409
    _send(node.client, "PUT", "/api/profile/listenbrainz", {"token": LB_TOKEN})
    r = node.client.put("/api/profile/listenbrainz/submit", json={"enabled": True})
    assert r.status_code == 200 and r.json()["submit"] is True and listenbrainz.wakes == 2


# -- who the node is: still asked ------------------------------------------------

async def _followed_nothing(pubkey):
    """device_auth._after_rotation, stood in for: nothing here follows a new key."""


def test_a_change_of_identity_still_takes_the_password_or_the_hosts_code(node, monkeypatch):
    monkeypatch.setattr(device_auth, "key_state", lambda: "ready")
    monkeypatch.setattr(device_auth, "_create_lock", asyncio.Lock())
    monkeypatch.setattr(device_auth, "_rotate_to", lambda *a: pytest.fail("rotated without the word"))
    monkeypatch.setattr(device_auth, "_start_birth", lambda *a: pytest.fail("a key started without the word"))
    for word in ({}, {"current_password": "the wrong one"}, {"pin": "WRNG-CODE"}):
        r, _ = _send(node.client, "POST", "/api/auth/change-identity",
                     {"username": "renamed", "password": "", **word})
        assert r.status_code == 403, word
    if node.anonymous:
        code = device_auth.issue_pin()
        rotated = []
        monkeypatch.setattr(device_auth, "_rotate_to", lambda *a: rotated.append(a[1]) or {
            "username": a[1], "invite_code": "renamed#AAAA-BBBB-CCCC", "public_key_hex": "cd" * 32,
            "anonymous": True})
        monkeypatch.setattr(device_auth, "_after_rotation", _followed_nothing)
        r, _ = _send(node.client, "POST", "/api/auth/change-identity",
                     {"username": "renamed", "password": "", "pin": code})
        assert r.status_code == 200 and rotated == ["renamed"]


# -- the agents' sign-ins ------------------------------------------------------

@pytest.fixture
def agents(monkeypatch):
    """Both CLIs installed, their sign-in drivers recorded: the Claude one
    accepting a pasted code, the Codex one in the device flow with its code
    parsed; `end(agent, snap)` is the driver's exit, said to the route's
    callback as the CLI's reader thread says it."""
    started, pasted, callbacks, code_reads = [], [], {}, []
    snap = {"running": True, "flow": "browser", "url": "https://example.test/authorize", "code": None,
            "accepts_code": True, "started_at": 1.0, "error": None}
    monkeypatch.setattr(claude_code, "get_claude_executable", lambda: Path("/bin/claude"))
    monkeypatch.setattr(claude_code, "get_state", lambda fresh=False: "not_authed")
    monkeypatch.setattr(claude_code, "prepare_signin", lambda cb: lambda: (
        callbacks.update(claude=cb) or started.append("claude") or dict(snap)))
    monkeypatch.setattr(claude_code, "take_signin_code", lambda code: lambda: pasted.append(code))
    monkeypatch.setattr(claude_code, "signin_snapshot", lambda: dict(snap))
    codex = {**snap, "flow": "device", "code": DEVICE_CODE, "accepts_code": False, "started_at": 2.0}
    monkeypatch.setattr(codex_cli, "get_codex_executable", lambda: Path("/bin/codex"))
    monkeypatch.setattr(codex_cli, "get_state", lambda fresh=False: "not_authed")
    monkeypatch.setattr(codex_cli, "prepare_signin", lambda cb, device: lambda: (
        callbacks.update(codex=cb) or started.append(("codex", device)) or dict(codex)))
    monkeypatch.setattr(codex_cli, "signin_snapshot", lambda: code_reads.append(1) or dict(codex))
    monkeypatch.setattr(codex_cli, "codex_auth_method", lambda: None)
    monkeypatch.setattr(codex_cli.auth, "verdict", lambda: None)
    monkeypatch.setattr(settings_router, "_tell_library_streams", lambda agent: None)

    def end(agent, ended):
        callbacks[agent]({**(snap if agent == "claude" else codex), "accepts_code": False, **ended})
    return SimpleNamespace(started=started, pasted=pasted, code_reads=code_reads, end=end)


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_a_sign_in_starts_on_the_box_alone_and_its_end_is_said(node, agents, agent, monkeypatch):
    monkeypatch.setattr(settings_router, "_said_address", lambda request: "192.0.2.47")
    payload = {"act": "page-1", **({"device": True} if agent == "codex" else {})}
    r, started = _send(node.client, "POST", f"/api/settings/ai/{agent}/signin", payload)
    assert r.status_code == 200 and agents.started and "grant" not in started
    assert _report(node, f"change.signin.{agent}") is None          # nothing changed yet
    agents.end(agent, {"running": False, "completed": True, "error": None})
    said = _report(node, f"change.signin.{agent}")
    assert said["data"]["act"] == _act("page-1") and said["data"]["address"] == "192.0.2.47"
    assert said["domain"] == "assistant" and said["report"]


def test_a_sign_in_this_nodes_pages_did_not_start_is_said_as_no_pages_own(node, agents):
    """A run that ends signed in with another start time than the page's
    start answered (a run a newer start replaced, one started elsewhere) is
    said all the same, as no page's own and from no address."""
    _send(node.client, "POST", "/api/settings/ai/claude/signin", {"act": "page-1"})
    agents.end("claude", {"running": False, "completed": True, "error": None, "started_at": 99.0})
    said = _report(node, "change.signin.claude")
    assert said["data"]["act"] == "" and said["data"]["address"] is None


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_a_sign_in_that_did_not_sign_in_is_not_said(node, agents, agent):
    _send(node.client, "POST", f"/api/settings/ai/{agent}/signin", {"device": True} if agent == "codex" else {})
    for ended in ({"completed": False, "cancelled": True, "error": None},
                  {"completed": False, "timed_out": True, "error": "Sign-in timed out"}):
        agents.end(agent, {"running": False, **ended})
    assert _report(node, f"change.signin.{agent}") is None


def test_the_claude_code_goes_in_sealed(node, agents):
    _send(node.client, "POST", "/api/settings/ai/claude/signin", {})
    r, _ = _send(node.client, "POST", "/api/settings/ai/claude/signin/code", {"code": CLAUDE_CODE})
    assert r.status_code == 200 and agents.pasted == [CLAUDE_CODE]
    _no_secret_in(node, r.text)


def test_the_codex_device_code_is_read_sealed_and_never_in_the_clear(node, agents):
    state = node.client.get("/api/settings/ai/codex/state").json()
    assert state["signin"]["code"] is None and state["signin"]["code_ready"] is True
    assert DEVICE_CODE not in json.dumps(state)
    r, _ = _send(node.client, "POST", "/api/settings/ai/codex/signin", {"device": True})
    assert r.status_code == 200 and agents.started == [("codex", True)]
    r, answer = _send(node.client, "POST", "/api/settings/ai/codex/signin/code", {})
    assert r.status_code == 200 and answer == {"code": DEVICE_CODE}
    _no_secret_in(node, r.text, json.dumps(state))


# -- the account email, through the real Worker ---------------------------------

@pytest.fixture
def mailbox(node, worker, monkeypatch):
    """This node born on the Worker; the P2P routes speaking as it, its
    address read from its node_info.json as the identity does."""
    key = nacl_signing.SigningKey(os.urandom(32))
    pub = key.verify_key.encode().hex()
    code = node_identity.make_invite_code("owner", bytes.fromhex(pub))
    assert _post(worker, "/birth-certificate", {
        "pubkey_hex": pub, "signature": key.sign(f"birth:{pub}".encode()).signature.hex()})["pubkey"] == pub

    info_path = node.dir / "node_info.json"
    info_path.write_text(json.dumps({**json.loads(info_path.read_text()), "public_key_hex": pub}))

    def identity():
        info = json.loads(info_path.read_text())
        return {"node_id": pub, "public_key_hex": pub, "username": "owner", "invite_code": code,
                "email": info.get("email", "")}

    class Key:
        @staticmethod
        def sign(message):
            return key.sign(message).signature

    async def cert(refresh=False):
        return json.loads(urllib.request.urlopen(f"{worker}/birth-certificate?pubkey={pub}").read())
    monkeypatch.setattr(p2p, "VERIFY_WORKER_URL", worker)
    monkeypatch.setattr(p2p, "_get_identity", identity)
    monkeypatch.setattr(p2p, "_get_private_key", lambda: Key)
    monkeypatch.setattr(p2p, "_own_birth_cert", cert)

    def mailed_code(to):
        mails = json.loads(urllib.request.urlopen(worker + "/__harness/mails", timeout=10).read())
        mine = [m for m in mails if m["to"] == [to]]
        return re.search(r'monospace;">([A-Z0-9]{6})<', mine[-1]["html"]).group(1) if mine else None
    return SimpleNamespace(code=mailed_code)


def _email(node):
    return json.loads((node.dir / "node_info.json").read_text())["email"]


def test_the_email_moves_on_the_box_alone_is_said_and_its_code_needs_no_grant(node, mailbox):
    address = "owner-b93@example.org"
    r, saved = _send(node.client, "PUT", "/api/p2p/account/email", {"email": address, "act": "page-1"})
    assert r.status_code == 200 and _email(node) == address and "grant" not in saved
    # and in the account's file, which a lost node_info.json is made again from
    assert json.loads((node.dir / "account.json").read_text())["email"] == address
    said = _report(node, "change.email")
    assert said["data"]["email"] == address and said["data"]["act"] == _act("page-1") and said["domain"] == "account"
    assert node.client.get("/api/p2p/email/status").json()["changed_at"] == said["since"]

    r, sent = _send(node.client, "POST", "/api/p2p/email/send-code", {})
    assert r.status_code == 200 and "grant" not in sent
    code = mailbox.code(address)
    assert code
    r, verified = _send(node.client, "POST", "/api/p2p/email/verify-code", {"code": code})
    assert r.status_code == 200 and verified["verified"] is True
    with psycopg2.connect(node.dsn) as c, c.cursor() as cur:
        cur.execute("SELECT email_verified FROM user_profile WHERE id = 1")
        assert cur.fetchone()[0] is True
    assert code not in node.caplog.text


def test_a_code_the_worker_refuses_is_refused_in_the_workers_words(node, mailbox):
    """Wrong tries are told as such, and past the Worker's five the code is
    spent: told to send a new one, which a right code after them is too."""
    address = "owner-i5@example.org"
    _send(node.client, "PUT", "/api/p2p/account/email", {"email": address, "act": "page-1"})
    _send(node.client, "POST", "/api/p2p/email/send-code", {})
    code = mailbox.code(address)
    wrong = "AAAAAA" if code != "AAAAAA" else "BBBBBB"
    said = [_send(node.client, "POST", "/api/p2p/email/verify-code", {"code": wrong})[0] for _ in range(4)]
    assert {(r.status_code, r.json()["detail"]) for r in said} == {(400, "Invalid or expired code")}
    _send(node.client, "POST", "/api/p2p/email/verify-code", {"code": wrong})
    r, _ = _send(node.client, "POST", "/api/p2p/email/verify-code", {"code": code})
    assert (r.status_code, r.json()["detail"]) in {
        (400, "Too many wrong codes. Send a new one and enter it."),
        (429, "The verification service is busy — please try again in about 24 hours.")}


def test_the_workers_word_on_an_address_is_kept_only_while_the_file_names_it(node, monkeypatch):
    """The second review's F5: the Worker is asked after the address's
    write, and its yes is written only while node_info.json still names that
    address under that key — read then, never a copy read before the act."""
    info = node.dir / "node_info.json"
    pub = "ab" * 32
    info.write_text(json.dumps({**json.loads(info.read_text()), "public_key_hex": pub}))
    monkeypatch.setattr(p2p, "_get_identity", lambda: {"public_key_hex": pub, "email": _email(node)})
    meanwhile = {}

    async def mapped(identity):
        if meanwhile:                                 # the owner's next address, or a rotation, landing meanwhile
            info.write_text(json.dumps({**json.loads(info.read_text()), **meanwhile}))
        return {"verified": True, "birth_cert": {"pubkey": pub}}
    monkeypatch.setattr(p2p, "_check_email_upgrade", mapped)

    def put(address):
        r, saved = _send(node.client, "PUT", "/api/p2p/account/email", {"email": address, "act": "page-1"})
        assert r.status_code == 200
        data = json.loads(info.read_text())
        return saved["email_verified"], (data["email"], data["email_verified"], data["public_key_hex"])

    assert put("first@example.org") == (True, ("first@example.org", True, pub))
    meanwhile.update(email="next@example.org")
    assert put("second@example.org") == (False, ("next@example.org", False, pub))
    meanwhile.clear()
    meanwhile.update(public_key_hex="cd" * 32)
    assert put("third@example.org") == (False, ("third@example.org", False, "cd" * 32))


@pytest.mark.parametrize("moved", ["address", "key", None])
@pytest.mark.parametrize("route", ["status", "verify-code"])
def test_the_workers_late_yes_is_not_for_the_address_or_the_key_set_meanwhile(node, monkeypatch, route, moved):
    """The owner sets another address, or changes the key, while the Worker
    answers about the one before: its yes marks nothing, and the next look
    asks about the address of now (until 2026-12-25 both of these routes
    recorded it, and Profile said an address nobody proved was verified)."""
    info, pub, asked = node.dir / "node_info.json", "ab" * 32, []
    info.write_text(json.dumps({**json.loads(info.read_text()), "public_key_hex": pub, "email": "first@example.org",
                                "email_verified": False}))
    monkeypatch.setattr(p2p, "_get_identity", lambda: {
        "public_key_hex": pub, "email": _email(node), "invite_code": "owner#ABCD-EF01-2345", "username": "owner"})
    monkeypatch.setattr(p2p, "_sign_message", lambda message: "cd" * 64)

    async def cert(refresh=False):
        return {"pubkey": pub}
    monkeypatch.setattr(p2p, "_own_birth_cert", cert)

    async def yes(*a):
        asked.append(_email(node))
        if len(asked) == 1 and moved == "address":
            await asyncio.to_thread(p2p._write_email, info, "second@example.org")
        elif len(asked) == 1 and moved == "key":
            info.write_text(json.dumps({**json.loads(info.read_text()), "public_key_hex": "cd" * 32}))
        return {"verified": len(asked) == 1, "birth_cert": {"pubkey": pub}}
    monkeypatch.setattr(p2p, "_check_email_upgrade", yes)
    monkeypatch.setattr(p2p, "_worker_post", yes)
    monkeypatch.setattr(p2p_identity, "save_certificate", lambda settings, cert: False)
    p2p._record_email_verified(False)

    held = []

    def another_writer() -> None:                    # an address's write, or a rotation's, as this one is made
        free = device_auth._grant_lock.acquire(blocking=False)
        held.append(not free)
        if free:
            device_auth._grant_lock.release()
    record = p2p._record_email_verified

    def recorded(verified):
        writer = threading.Thread(target=another_writer)
        writer.start()
        writer.join()
        record(verified)
    monkeypatch.setattr(p2p, "_record_email_verified", recorded)

    kept = moved is None
    if route == "status":
        said = node.client.get("/api/p2p/email/status").json()
        assert (said["email"], said["verified"]) == ("first@example.org", kept)
    else:
        r, said = _send(node.client, "POST", "/api/p2p/email/verify-code", {"code": "ABC123"})
        if kept:
            assert said == {"verified": True, "email": "first@example.org"}
        else:                                        # the page says "Verified." of every other answer
            assert (r.status_code, r.json()["detail"]) == (400, "Invalid or expired code")
    file = json.loads(info.read_text())
    assert file["email_verified"] is kept and p2p._recorded_verified() is kept
    if kept:
        assert held == [True]                        # one step with the address's own write
    now = node.client.get("/api/p2p/email/status").json()
    assert (now["email"], now["verified"]) == (file["email"], kept)
    assert asked == (["first@example.org"] if kept else ["first@example.org", file["email"]])


# -- invite links ----------------------------------------------------------------

def test_a_link_with_rights_is_minted_on_the_box_alone_and_said(node):
    r, minted = _send(node.client, "POST", "/api/p2p/tokens", {"label": "club", "rights": ["can_message"],
                                                               "act": "page-1"})
    assert r.status_code == 200 and _tokens(node.dsn) == [("club", None, ["can_message"])]
    said = _report(node, "change.invite_link")
    assert said["data"]["change"] == "made" and said["data"]["label"] == "club"
    assert said["data"]["rights"] == ["can_message"] and said["data"]["act"] == _act("page-1")


def test_a_link_without_rights_is_a_friends_add_and_is_not_said(node):
    r, minted = _send(node.client, "POST", "/api/p2p/tokens", {"label": "plain", "rights": []})
    assert r.status_code == 200 and minted["share_string"].endswith(minted["id"])
    assert _tokens(node.dsn) == [("plain", None, [])]
    assert _report(node, "change.invite_link") is None


def test_a_patch_lands_on_the_box_alone_and_only_a_widening_is_said(node):
    r, minted = _send(node.client, "POST", "/api/p2p/tokens", {"label": "plain", "rights": [], "max_uses": 2,
                                                               "expires_at": "2030-01-01T00:00:00Z"})
    path = f"/api/p2p/tokens/{minted['id']}"
    r, _ = _send(node.client, "PATCH", path, {"label": "vinyl club", "max_uses": 1})
    assert r.status_code == 200 and _report(node, "change.invite_link") is None
    for n, widening in enumerate(({"rights": ["can_message", "can_search"]}, {"max_uses": 10},
                                  {"expires_at": ""}), start=1):
        r, _ = _send(node.client, "PATCH", path, {**widening, "act": f"page-{n}"})
        assert r.status_code == 200, widening
        said = _report(node, "change.invite_link")
        assert said["data"]["change"] == "widened" and said["data"]["count"] == n
        assert said["data"]["label"] == "vinyl club" and said["data"]["act"] == _act(f"page-{n}")
    assert said["data"]["rights"] == ["can_message", "can_search"]
    assert _tokens(node.dsn) == [("vinyl club", 10, ["can_message", "can_search"])]
    r, _ = _send(node.client, "PATCH", "/api/p2p/tokens/00000000-0000-0000-0000-000000000000", {"label": "x"})
    assert r.status_code == 404


def test_a_re_accept_signs_only_the_snapshot_and_a_token_the_node_knows_the_friend_by(node):
    """An established token friend presents another link's id, a grant
    naming rights of its own making, or nothing of ours: the re-accept's
    grant carries the rights snapshotted at the join — empty stays empty,
    though the owner has widened the link it joined since — and the token
    it joined through; a friend with no such token is known by a grant this
    node signed for that same guest, not revoked here; else none is signed."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    import invite_tokens
    own = Ed25519PrivateKey.generate()
    own_pub = own.public_key().public_bytes_raw().hex()
    guest = "ab" * 32
    _, plain = _send(node.client, "POST", "/api/p2p/tokens", {"label": "plain", "rights": []})
    _, club = _send(node.client, "POST", "/api/p2p/tokens", {"label": "club", "rights": ["can_message", "can_search"]})
    with psycopg2.connect(node.dsn) as c, c.cursor() as cur:
        cur.execute("""INSERT INTO friends (username, public_key_hex, invite_code, source, source_token_id)
                       VALUES ('guest', %s, 'guest#AAAA-BBBB-CCCC', 'token', %s) RETURNING id""",
                    (guest, plain["id"]))
        fid = cur.fetchone()[0]
        # the link it joined through widened since, by the owner
        cur.execute("INSERT INTO invite_token_rights (token_id, p2p_right) VALUES (%s, 'can_message')",
                    (plain["id"],))
        forged = {"token_id": club["id"], "rights": ["can_message", "can_search"], "guest_pubkey": guest}
        signed = invite_tokens.sign_grant(own, club["id"], ["can_message"], guest, own_pub)
        for grant in (forged, signed, None):
            assert invite_tokens.reaccept_terms(c, fid, grant, own_pub, guest) == (plain["id"], [])
        invite_tokens.snapshot_rights(c, fid, ["can_message"])
        assert invite_tokens.reaccept_terms(c, fid, forged, own_pub, guest) == (plain["id"], ["can_message"])

        cur.execute("UPDATE friends SET source_token_id = NULL WHERE id = %s", (fid,))
        assert invite_tokens.reaccept_terms(c, fid, forged, own_pub, guest) == (None, ["can_message"])
        assert invite_tokens.reaccept_terms(c, fid, signed, own_pub, guest) == (club["id"], ["can_message"])
        other = invite_tokens.sign_grant(own, club["id"], ["can_message"], "cd" * 32, own_pub)
        assert invite_tokens.reaccept_terms(c, fid, other, own_pub, guest)[0] is None
        cur.execute("UPDATE invite_tokens SET revoked_at = NOW() WHERE id = %s", (club["id"],))
        assert invite_tokens.reaccept_terms(c, fid, signed, own_pub, guest)[0] is None
        cur.execute("DELETE FROM friends WHERE id = %s", (fid,))


# -- a sign-in link a paired browser makes (B-424) -------------------------------

@pytest.fixture
def link_node(node, monkeypatch):
    """`node`, and its routes behind the signing middleware as a node runs
    them (`signed_client`: the link's route acts under the token that signed
    it), with two addresses of its own, no sign-in link yet, no wrong code
    recorded, its minted codes and its epoch its own."""
    import collections

    import auth_hmac
    import device_links
    monkeypatch.setattr(device_links, "_own_addresses", lambda: [
        {"address": "192.168.7.20", "kind": "lan"}, {"address": "100.64.0.10", "kind": "tailnet"}])
    monkeypatch.delenv("UVICORN_PORT", raising=False)
    monkeypatch.setattr(device_auth, "_link", None)
    monkeypatch.setattr(device_auth, "_minted", collections.OrderedDict())
    monkeypatch.setattr(device_auth, "_links_minted", collections.OrderedDict())
    monkeypatch.setattr(device_auth, "_epoch_cache", None)
    monkeypatch.setattr(device_auth, "_pin_recorded", 0)
    monkeypatch.setattr(device_auth, "_pin_unrecorded", 0)
    monkeypatch.setattr(auth_hmac, "_allowed_hosts", {"testserver"})
    monkeypatch.setattr(auth_hmac, "_seen", type(auth_hmac._seen)())
    monkeypatch.setattr(auth_hmac, "_seen_wall", [])
    monkeypatch.setattr(auth_hmac, "_seen_order", collections.deque())
    with psycopg2.connect(node.dsn) as c, c.cursor() as cur:
        cur.execute("DELETE FROM user_settings WHERE key IN (%s, 'auth.token_epoch')", (device_auth.PIN_FAILURES_KEY,))
        cur.execute("TRUNCATE pairing_codes, sign_in_link_codes")
    app = FastAPI()
    for module in (auth_router, settings_router):
        app.include_router(module.router)
    app.add_middleware(auth_hmac.HMACAuthMiddleware, secret_path=auth_hmac.secret_path())
    return SimpleNamespace(**vars(node), signed_client=TestClient(app))


def _signed_post(node, path, body: bytes, key: bytes = None):
    """POST `body` signed with the node's device token as it is now — a
    paired browser's request — or with `key` (the host's: the launcher's)."""
    from test_request_signing import signed
    key = key or device_auth.current_token(auth_router._secret()).encode()
    return node.signed_client.post(path, content=body,
                            headers={**signed("POST", path, body, key=key), "Content-Type": "application/json"})


def _signed(node, path, payload, key: bytes = None):
    envelope, open_ = _seal(node.client, payload)
    r = _signed_post(node, path, json.dumps(envelope).encode(), key)
    return r, (open_(r) if r.status_code == 200 else None)


def _make_link(node):
    """A sign-in link made through the box: the answer, and the code its
    links carry."""
    r, answer = _signed(node, "/api/auth/sign-in-link", {})
    assert r.status_code == 200
    code = answer["links"][0]["url"].split("#pair=")[1]
    assert code not in r.text                                # sealed
    return answer, code


def _pair(node, code):
    r, answer = _send(node.client, "POST", "/api/auth/pair", {"code": code})
    return r.status_code, answer


def test_a_sign_in_link_pairs_one_browser_once_and_its_use_is_said(link_node, monkeypatch):
    """Profile › Add a device makes the link as it opens (B-424, round 2):
    its making is the owner's own look, not news; its use is — with the
    address the node sees — and its words say to sign the others out."""
    node = link_node
    answer, code = _make_link(node)
    assert [l["url"] for l in answer["links"]] == [f"http://192.168.7.20:8800/#pair={code}",
                                                  f"http://100.64.0.10:8800/#pair={code}"]
    assert answer["pair_seconds"] == device_auth.PIN_TTL_SECONDS
    assert len(code.replace("-", "")) == 28                  # 140 bits, as the host's
    assert _report(node, "change.sign_in_link") is None      # made: nothing said
    monkeypatch.setattr(settings_router, "_said_address", lambda request: "192.0.2.47")
    status, paired = _pair(node, code.lower())
    assert status == 200 and paired == {"token": device_auth.current_token(auth_router._secret()), "host": False}
    used = _report(node, "change.sign_in_link")
    assert used["report"] and used["domain"] == "account"
    assert used["data"]["address"] == "192.0.2.47" and used["data"]["count"] == 1
    assert used["data"]["act"] == ""                         # no page's own: every page tells it
    assert _pair(node, code) == (401, None)                  # once
    assert _report(node, "change.sign_in_link")["data"]["count"] == 1    # a refusal is no use
    assert _setting(node.dsn, device_auth.PIN_FAILURES_KEY) is None    # a spent link is no guess
    with psycopg2.connect(node.dsn) as c, c.cursor() as cur:
        cur.execute("SELECT 1 FROM sign_in_link_codes WHERE digest = %s", (device_auth._digest(code),))
        assert cur.fetchone()                                # the node's record of the links it made
        cur.execute("SELECT count(*) FROM pairing_codes")
        assert cur.fetchone()[0] == 0                        # the host's record is the host's codes alone
    assert code not in json.dumps(used)
    assert code not in node.caplog.text and code.lower() not in node.caplog.text
    assert "sign-in link made" in node.caplog.text and "a sign-in link paired a browser" in node.caplog.text


def test_a_new_link_ends_the_one_before_at_once(link_node):
    """Opening Add a device again makes a new link; the one before pairs no
    more — and is no guess."""
    node = link_node
    _, first = _make_link(node)
    _, second = _make_link(node)
    assert first != second
    assert _pair(node, first) == (401, None)                 # no grace: nothing redraws a link
    assert _pair(node, second)[0] == 200
    assert _setting(node.dsn, device_auth.PIN_FAILURES_KEY) is None


def test_a_link_past_its_minutes_pairs_nothing_and_is_no_guess(link_node, monkeypatch):
    node = link_node
    _, code = _make_link(node)
    monkeypatch.setitem(device_auth._link, "expires_at", device_auth.time.time() - 1)
    assert _pair(node, code) == (401, None)
    assert _report(node, "change.sign_in_link") is None
    assert _setting(node.dsn, device_auth.PIN_FAILURES_KEY) is None
    assert _pair(node, "AAAA-BBBB-CCCC-DDDD-EEEE-FFFF-GGGG") == (401, None)
    assert _setting(node.dsn, device_auth.PIN_FAILURES_KEY)["count"] == 1      # a code never minted is told


def test_signing_out_every_other_device_ends_the_link(link_node):
    node = link_node
    _, code = _make_link(node)
    r, _ = _signed(node, "/api/auth/logout-all", {})
    assert r.status_code == 200
    assert _pair(node, code) == (401, None)


def test_a_token_signed_out_while_its_request_was_on_its_way_makes_no_link(link_node, monkeypatch):
    """Review round 2, F1: a token Sign out › "All other devices" ends
    between its request's check and the link's making gets no link into the
    token that replaced it — the page hears its token is dead, and nothing
    of the live link or the minted record is spent."""
    node = link_node
    _, live = _make_link(node)
    minted = list(device_auth._minted), list(device_auth._links_minted)
    made = device_auth.mint_link

    def signed_out_on_the_way(*args):
        device_auth.bump_epoch()
        return made(*args)
    monkeypatch.setattr(device_auth, "mint_link", signed_out_on_the_way)
    r, _ = _signed(node, "/api/auth/sign-in-link", {})
    assert r.status_code == 401 and r.headers["x-sautium-auth-error"] == "bad-sig"
    assert (list(device_auth._minted), list(device_auth._links_minted)) == minted
    assert _pair(node, live) == (401, None)                  # the epoch's move ended the one before
    monkeypatch.setattr(device_auth, "mint_link", made)
    _, code = _make_link(node)                               # the token of now makes one
    assert _pair(node, code)[0] == 200


def test_a_link_pairs_into_the_token_it_was_checked_against(link_node, monkeypatch):
    """The token a link hands out is the grant's it matched, never one read
    after it: a new account landing between the two reads pairs nothing
    into it."""
    node = link_node
    _, code = _make_link(node)
    made_under = device_auth._link["grant"]
    taken = device_auth.take_link

    def account_lands_after_the_check(given):
        grant = taken(given)
        monkeypatch.setattr(device_auth, "_account_id_cache", "a-new-account")
        return grant
    monkeypatch.setattr(device_auth, "take_link", account_lands_after_the_check)
    status, paired = _pair(node, code)
    assert status == 200 and paired["token"] == device_auth.token_of(auth_router._secret(), made_under)
    assert paired["token"] != device_auth.current_token(auth_router._secret())


def test_a_link_is_never_the_hosts_word(link_node, monkeypatch):
    """A link pairs a browser and nothing more: a change of who the node is
    refuses it as the host's code — and spends nothing of it."""
    node = link_node
    _, code = _make_link(node)
    monkeypatch.setattr(device_auth, "key_state", lambda: "ready")
    monkeypatch.setattr(device_auth, "_create_lock", asyncio.Lock())
    monkeypatch.setattr(device_auth, "_rotate_to", lambda *a: pytest.fail("rotated on a browser's link"))
    monkeypatch.setattr(device_auth, "_start_birth", lambda *a: pytest.fail("a key started on a browser's link"))
    r, _ = _signed(node, "/api/auth/change-identity", {"username": "renamed", "password": "", "pin": code})
    assert r.status_code == 403
    assert asyncio.run(device_auth.redeem_pin(code)) is False
    assert _pair(node, code)[0] == 200                       # still the one use it was made for
    assert _setting(node.dsn, device_auth.PIN_FAILURES_KEY) is None


def test_the_hosts_code_pairs_as_the_hosts_and_is_not_said(link_node):
    node = link_node
    code = device_auth.issue_pin()
    assert _pair(node, code) == (200, {"token": device_auth.current_token(auth_router._secret()), "host": True})
    assert _pair(node, code)[0] == 200                       # the host's pairs until it expires
    assert _report(node, "change.sign_in_link") is None
    _make_link(node)
    assert device_auth.pin_state()["code"] == code           # a link leaves the host's code as it was


def test_a_node_that_knows_no_address_of_its_own_mints_nothing(link_node, monkeypatch):
    import device_links
    monkeypatch.setattr(device_links, "_own_addresses", lambda: [])
    r, answer = _signed(link_node, "/api/auth/sign-in-link", {})
    assert r.status_code == 200 and answer == {"links": [], "pair_seconds": 0}
    assert device_auth._link is None


def test_of_two_browsers_sending_one_link_at_once_one_pairs(link_node):
    import threading
    _, code = _make_link(link_node)
    start = threading.Barrier(8)
    took = []

    def send():
        start.wait()
        took.append(device_auth.take_link(code) is not None)
    threads = [threading.Thread(target=send) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(took) == [False] * 7 + [True]


def test_the_link_is_made_on_the_box_alone_and_for_a_signer_alone(link_node):
    assert link_node.signed_client.post("/api/auth/sign-in-link", json={}).status_code == 401
    r = _signed_post(link_node, "/api/auth/sign-in-link", b"{}")
    assert r.status_code == 400 and r.headers["x-sautium-auth-error"] == "unboxed"
    assert device_auth._link is None


# -- Sign out › "All other devices", bound to the token that signed it (B-427 F2) --

class _BothChecked:
    """Between the signing middleware and the routes: a request to `path`
    waits here until `count` of them have been checked, so each was checked
    before any acts — two sign-outs sent at once, signed by the one token
    every paired browser holds."""

    def __init__(self, app, path: str, count: int):
        self.app, self.path, self.count = app, path, count
        self.arrived = 0
        self.all_in = asyncio.Event()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] == self.path:
            self.arrived += 1
            if self.arrived == self.count:
                self.all_in.set()
            await self.all_in.wait()
        await self.app(scope, receive, send)


def _at_once(node, path, count):
    """`count` sealed requests to `path`, each signed with the device token
    of now, sent at once through the signing middleware, each checked before
    any acts (_BothChecked): `(status, opened answer)` of each."""
    import httpx

    import auth_hmac
    from test_request_signing import signed
    key = device_auth.current_token(auth_router._secret()).encode()
    sent = []
    for _ in range(count):
        envelope, open_ = _seal(node.client, {})
        body = json.dumps(envelope).encode()
        sent.append((body, {**signed("POST", path, body, key=key), "Content-Type": "application/json"}, open_))
    app = FastAPI()
    app.include_router(auth_router.router)
    app.add_middleware(_BothChecked, path=path, count=count)
    app.add_middleware(auth_hmac.HMACAuthMiddleware, secret_path=auth_hmac.secret_path())

    async def send_all():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as c:
            return await asyncio.gather(*(c.post(path, content=body, headers=headers)
                                          for body, headers, _ in sent))
    answers = asyncio.run(send_all())
    return [(r.status_code, open_(r) if r.status_code == 200 else None)
            for r, (_, _, open_) in zip(answers, sent)]


def _signs(node, token):
    """Whether a request `token` signs passes the signing middleware."""
    from test_request_signing import signed
    body = b"{}"
    r = node.signed_client.post("/api/auth/sign-in-link", content=body,
                                headers={**signed("POST", "/api/auth/sign-in-link", body, key=token.encode()),
                                         "Content-Type": "application/json"})
    return r.headers.get("x-sautium-auth-error") != "bad-sig"


def test_two_sign_outs_signed_by_one_token_at_once_move_the_epoch_once(link_node):
    """Two "All other devices" from browsers that hold the one token — two
    tabs of a browser, or the owner's phone and another device — are both
    checked under the epoch of now. The first to act moves it and takes the
    new token; the second moves nothing and takes none (`already`): it never
    ends the token the first was just handed, and no answer is a 401 a page
    reads as its own token's death."""
    node = link_node
    old = device_auth.current_token(auth_router._secret())
    answers = _at_once(node, "/api/auth/logout-all", 2)
    new = device_auth.current_token(auth_router._secret())
    assert [status for status, _ in answers] == [200, 200]
    assert new != old
    assert sorted((a for _, a in answers), key=lambda a: "token" in a) == [{"already": True}, {"token": new}]
    assert _setting(node.dsn, "auth.token_epoch") == 1                 # moved once
    assert _signs(node, new) and not _signs(node, old)


def test_a_sign_out_whose_token_ended_on_its_way_moves_nothing_and_takes_nothing(link_node, monkeypatch):
    """B-427 F2, as PAIR-LINK-1's F1: another sign-out lands between this
    one's check and its act. Before, this one moved the epoch again and its
    signer took the newest token, so a device the owner had just signed out
    stayed signed in, and the owner was out. Now it moves nothing and is
    handed no token: the token the first sign-out handed out stays the one
    that signs."""
    node = link_node
    acted = device_auth.sign_out_others
    landed = []

    def another_landed_first(*args):
        device_auth.bump_epoch()
        landed.append(device_auth.current_token(auth_router._secret()))
        return acted(*args)
    monkeypatch.setattr(device_auth, "sign_out_others", another_landed_first)
    r, answer = _signed(node, "/api/auth/logout-all", {})
    assert r.status_code == 200 and answer == {"already": True}
    assert device_auth.current_token(auth_router._secret()) == landed[0]
    assert _setting(node.dsn, "auth.token_epoch") == 1
    assert _signs(node, landed[0])
    monkeypatch.setattr(device_auth, "sign_out_others", acted)
    r, answer = _signed(node, "/api/auth/logout-all", {})          # the token of now signs the others out
    assert answer == {"token": device_auth.current_token(auth_router._secret())}
    assert _setting(node.dsn, "auth.token_epoch") == 2


def test_a_sign_out_hands_back_the_token_of_the_account_it_checked(link_node, monkeypatch):
    """Review: the token a sign-out hands back names the account its check
    read, never one written from a thread meanwhile (the setup's undo)."""
    node = link_node
    checked = device_auth._grant()
    bumped = device_auth._next_epoch

    def an_account_lands_meanwhile():
        epoch = bumped()
        monkeypatch.setattr(device_auth, "_account_id_cache", "another account")
        return epoch
    monkeypatch.setattr(device_auth, "_next_epoch", an_account_lands_meanwhile)
    r, answer = _signed(node, "/api/auth/logout-all", {})
    assert answer == {"token": device_auth.token_of(auth_router._secret(), (checked[0] + 1, checked[1]))}
    assert answer["token"] != device_auth.current_token(auth_router._secret())


def test_the_hosts_own_key_signs_every_other_device_out_bound_to_no_token(link_node):
    """The launcher and the MCP server sign with the server secret, which no
    epoch ends: their sign-out moves the epoch, and the token comes back."""
    from test_request_signing import signed
    node = link_node
    envelope, open_ = _seal(node.client, {})
    body = json.dumps(envelope).encode()
    r = node.signed_client.post("/api/auth/logout-all", content=body,
                                headers={**signed("POST", "/api/auth/logout-all", body, key=auth_router._secret()),
                                         "Content-Type": "application/json"})
    assert r.status_code == 200
    assert open_(r) == {"token": device_auth.current_token(auth_router._secret())}
    assert _setting(node.dsn, "auth.token_epoch") == 1


# -- a change held open across a sign-out (B-431) ---------------------------------

def _headers(method, path, body, key):
    from test_request_signing import signed
    return {**signed(method, path, body, key=key), "Content-Type": "application/json"}


def _held_across(node, method, path, body: bytes, key: bytes, meanwhile=None):
    """`body` to `path`, signed with `key`, through the signing middleware
    over the node's routes (`signed_client`'s app), its body sent in two
    halves. Between them — its headers checked, the rest of its body on its
    way — `meanwhile`, a POST `(path, body, key)`, is sent whole on the same
    node. The held request's answer, and `meanwhile`'s."""
    import httpx

    async def run():
        on_its_way, go_on = asyncio.Event(), asyncio.Event()

        async def halves():
            yield body[:len(body) // 2]
            on_its_way.set()
            await go_on.wait()
            yield body[len(body) // 2:]
        transport = httpx.ASGITransport(app=node.signed_client.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            held = asyncio.ensure_future(c.request(method, path, content=halves(),
                                                   headers=_headers(method, path, body, key)))
            await asyncio.wait_for(on_its_way.wait(), 10)
            other = None
            if meanwhile is not None:
                other_path, other_body, other_key = meanwhile
                other = await c.post(other_path, content=other_body,
                                     headers=_headers("POST", other_path, other_body, other_key))
            go_on.set()
            return await held, other
    return asyncio.run(run())


def _change(node, kind):
    """A change a paired browser makes: its path, its body, and whether it
    landed — the AI key through the box, the AI model in the clear."""
    if kind == "ai_key":
        envelope, _ = _seal(node.client, {"api_key": API_KEY, "act": "page-1"})
        return ("/api/settings/ai/key", json.dumps(envelope).encode(),
                lambda: _setting(node.dsn, "ai.api_key") == API_KEY)
    return ("/api/settings/ai/model", json.dumps({"model": "held"}).encode(),
            lambda: _setting(node.dsn, "ai.model") == "held")


@pytest.mark.parametrize("kind", ["ai_key", "ai_model"])
def test_a_change_held_open_across_a_sign_out_never_runs(link_node, kind):
    """B-431 (AUTH-LOWS-1's review F4): the middleware checked the token at
    the headers, and the route ran once the body was in, up to two minutes
    later. A device about to be signed out could hold a change open — the AI
    key, a setting — while the owner signed every other device out, and the
    change landed after. Now the token is asked again once the body is in:
    the change is refused as a dead token is, the route never runs, and
    nothing is said. The owner's own page, which holds the new token, sends
    the same body once more (its fetch wrapper's way with a refusal of a
    token it no longer holds), and it lands: the box was never opened."""
    node = link_node
    old = device_auth.current_token(auth_router._secret()).encode()
    path, body, landed = _change(node, kind)
    sign_out, open_out = _seal(node.client, {})
    held, out = _held_across(node, "PUT", path, body, old,
                             meanwhile=("/api/auth/logout-all", json.dumps(sign_out).encode(), old))
    assert out.status_code == 200
    new = open_out(out)["token"]
    assert new == device_auth.current_token(auth_router._secret())
    assert held.status_code == 401 and held.headers["x-sautium-auth-error"] == "bad-sig"
    assert not landed()
    assert _report(node, "change.ai_key") is None
    assert _setting(node.dsn, "auth.token_epoch") == 1
    assert "ended while its body was read" in node.caplog.text
    again = node.signed_client.put(path, content=body, headers=_headers("PUT", path, body, new.encode()))
    assert again.status_code == 200 and landed()
    _no_secret_in(node)


def test_a_change_held_open_lands_under_a_token_that_lives_or_the_hosts_key(link_node):
    """What the second check leaves as it was: a slow body under a token that
    lives lands, and so does one the host's own key signed (the launcher, the
    MCP server) across a sign-out, which ends no such key."""
    node = link_node
    secret = auth_router._secret()
    token = device_auth.current_token(secret).encode()
    body = json.dumps({"model": "slow"}).encode()
    held, _ = _held_across(node, "PUT", "/api/settings/ai/model", body, token)
    assert held.status_code == 200 and _setting(node.dsn, "ai.model") == "slow"
    sign_out, _ = _seal(node.client, {})
    body = json.dumps({"model": "the host's"}).encode()
    held, out = _held_across(node, "PUT", "/api/settings/ai/model", body, secret,
                             meanwhile=("/api/auth/logout-all", json.dumps(sign_out).encode(), token))
    assert out.status_code == 200 and _setting(node.dsn, "auth.token_epoch") == 1
    assert held.status_code == 200 and _setting(node.dsn, "ai.model") == "the host's"


# -- a change that outlasts a sign-out asks its token at its write (AUTH-LOWS-2) --

def test_a_change_queued_behind_the_nodes_busy_threads_meets_the_sign_out_at_its_write(link_node):
    """AUTH-LOWS-2's review F1: past the middleware's two checks a change
    still has the app's own way to its write — a thread of the node's — and
    a device whose token lives can keep every thread busy, so its change
    waits in their queue while the owner signs every other device out. The
    sign-out runs on the grant lane, at once, the Web UI's pool exhausted as
    well (the second review's F3, F4); the change, run after it, asks its
    token at its write and is refused as a dead token is, nothing written and
    nothing said. The owner's own page, which holds the new token, sends it
    again: its box was opened (`channel`), so it is sealed afresh, and it
    lands (auth.js: the fetch wrapper's resend, then boxedPost's)."""
    from concurrent.futures import ThreadPoolExecutor

    import httpx
    node = link_node
    old = device_auth.current_token(auth_router._secret()).encode()
    key_path, sign_out_path = "/api/settings/ai/key", "/api/auth/logout-all"
    envelope, _ = _seal(node.client, {"api_key": API_KEY, "act": "page-1"})
    key_body = json.dumps(envelope).encode()
    sign_out, open_out = _seal(node.client, {})
    out_body = json.dumps(sign_out).encode()

    async def run():
        loop = asyncio.get_running_loop()
        queued, gate = asyncio.Event(), threading.Event()

        class Busy(ThreadPoolExecutor):
            """The node's threads, the one there is busy; the change's write
            said as it joins their queue."""

            def submit(self, fn, *args, **kwargs):
                if getattr(getattr(fn, "args", (None,))[0], "__qualname__", "").startswith("put_ai_key."):
                    queued.set()
                return super().submit(fn, *args, **kwargs)
        loop.set_default_executor(Busy(max_workers=1))
        busy = loop.run_in_executor(None, gate.wait, 30)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=node.signed_client.app),
                                     base_url="http://testserver") as c:
            change = asyncio.ensure_future(c.put(key_path, content=key_body,
                                                 headers=_headers("PUT", key_path, key_body, old)))
            await asyncio.wait_for(queued.wait(), 10)
            pool, held = db_pool._get_pool(), []
            try:
                while True:
                    held.append(pool.getconn())
            except psycopg2.pool.PoolError:
                pass
            try:
                out = await asyncio.wait_for(c.post(sign_out_path, content=out_body,
                                                    headers=_headers("POST", sign_out_path, out_body, old)), 10)
            finally:
                for conn in held:
                    pool.putconn(conn)
            assert not change.done()
            gate.set()
            await busy
            return await asyncio.wait_for(change, 10), out
    change, out = asyncio.run(run())
    assert out.status_code == 200
    new = open_out(out)["token"]
    assert new == device_auth.current_token(auth_router._secret())
    assert _setting(node.dsn, device_auth._EPOCH_KEY) == device_auth._epoch()      # by the lane's own pool
    assert change.status_code == 401 and change.headers["x-sautium-auth-error"] == "bad-sig"
    assert _setting(node.dsn, "ai.api_key") is None and _report(node, "change.ai_key") is None
    assert "ended while its body was read" not in node.caplog.text     # past the middleware: the write refused it
    again = node.signed_client.put(key_path, content=key_body, headers=_headers("PUT", key_path, key_body,
                                                                                new.encode()))
    assert again.status_code == 400 and again.headers["x-sautium-auth-error"] == "channel"
    envelope, _ = _seal(node.client, {"api_key": API_KEY, "act": "page-1"})
    key_body = json.dumps(envelope).encode()
    again = node.signed_client.put(key_path, content=key_body, headers=_headers("PUT", key_path, key_body,
                                                                                new.encode()))
    assert again.status_code == 200 and _setting(node.dsn, "ai.api_key") == API_KEY
    _no_secret_in(node, change.text)


def test_a_sign_out_waits_for_the_act_in_its_commit_and_the_act_after_it_meets_it(monkeypatch):
    """The second review's F8, the lock itself: a bound act in its commit
    holds _grant_lock, so a sign-out from another thread moves the epoch
    only after that commit — the act landed under the token it checked —
    and the same token's next act is refused."""
    from routers import settings as settings_router
    secret, stored = b"a node secret", {}
    monkeypatch.setattr(settings_router, "_write", stored.__setitem__)
    monkeypatch.setattr(device_auth, "_epoch_cache", 0)
    monkeypatch.setattr(device_auth, "_account_id_cache", "an-account")
    signed_by = hashlib.sha256(device_auth.current_token(secret).encode()).digest()
    inside, release, landed, out = threading.Event(), threading.Event(), [], []

    def commit():
        inside.set()
        assert release.wait(10)
        landed.append(device_auth._epoch())

    act = threading.Thread(target=device_auth.act_under, args=(secret, signed_by, commit))
    act.start()
    assert inside.wait(10)
    sign_out = threading.Thread(target=lambda: out.append(device_auth.sign_out_others(secret, signed_by)))
    sign_out.start()
    sign_out.join(0.3)
    assert sign_out.is_alive() and stored == {}                   # held at the commit's lock
    release.set()
    act.join(10)
    sign_out.join(10)
    assert landed == [0]
    assert out == [device_auth.current_token(secret)] and stored == {device_auth._EPOCH_KEY: 1}
    with pytest.raises(device_auth.SignedOut):
        device_auth.act_under(secret, signed_by, commit)
    assert landed == [0]


class _EndsPastTheDoor:
    """Between the signing middleware and the routes: the token that signed
    the first request ends once the middleware has let it through — a
    sign-out landing on the app's own way to the route's act."""

    def __init__(self, app):
        self.app, self.ended = app, False

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and not self.ended:
            self.ended = True
            device_auth.bump_epoch()
        await self.app(scope, receive, send)


def _terms_now():
    from desktop.p2p import terms
    shown = terms.current_text()
    return {"answer": "accept", "version": shown["version"], "sha256": shown["sha256"]}


# A node the owner's device names: a stranger until a friend act lets it in
STRANGER_PUB = "cd" * 32
STRANGER_CODE = node_identity.make_invite_code("stranger", bytes.fromhex(STRANGER_PUB))


def _no_contact(node, monkeypatch) -> dict:
    """No contact, request or sent invite yet."""
    with psycopg2.connect(node.dsn) as c, c.cursor() as cur:
        cur.execute("TRUNCATE friends, sent_invites, friend_requests CASCADE")
    return {}


def _an_invite_to_send(node, monkeypatch) -> dict:
    """This node's account with its email verified, born on a Worker that
    sends every invite it is asked to (its sends kept in `node.sent`)."""
    _no_contact(node, monkeypatch)

    async def verified():
        return {"email": "owner@example.org", "verified": True}

    async def cert(refresh=False):
        return {"pubkey": "ab" * 32}

    async def send(path, payload):
        node.sent.append(path)
        return {"status": "sent", "verified_sender": True, "invite_id": str(uuid.uuid4())}
    node.sent = []
    monkeypatch.setattr(p2p, "_get_identity", lambda: {
        "invite_code": node_identity.make_invite_code("owner", bytes.fromhex("ab" * 32)),
        "public_key_hex": "ab" * 32, "username": "owner", "email": "owner@example.org"})
    monkeypatch.setattr(p2p, "email_status", verified)
    monkeypatch.setattr(p2p, "_own_birth_cert", cert)
    monkeypatch.setattr(p2p, "_sign_message", lambda message: "cd" * 64)
    monkeypatch.setattr(p2p, "_worker_post", send)
    return {}


def _a_request(node, monkeypatch) -> dict:
    """The stranger added this node's code: its request waits for Add back."""
    _no_contact(node, monkeypatch)
    with psycopg2.connect(node.dsn) as c, c.cursor() as cur:
        cur.execute("INSERT INTO friend_requests (invite_code, public_key_hex, username, requested_at)"
                    " VALUES (%s, %s, 'stranger', now()) RETURNING id", (STRANGER_CODE, STRANGER_PUB))
        return {"id": cur.fetchone()[0]}


def _a_blocked_friend(node, monkeypatch) -> dict:
    _no_contact(node, monkeypatch)
    with psycopg2.connect(node.dsn) as c, c.cursor() as cur:
        cur.execute("INSERT INTO friends (username, public_key_hex, invite_code, is_blocked)"
                    " VALUES ('stranger', %s, %s, TRUE) RETURNING id", (STRANGER_PUB, STRANGER_CODE))
        return {"id": cur.fetchone()[0]}


def _contacts(dsn):
    with psycopg2.connect(dsn) as c, c.cursor() as cur:
        cur.execute("SELECT invite_code, is_blocked FROM friends ORDER BY id")
        return cur.fetchall()


def _invites_kept(dsn):
    with psycopg2.connect(dsn) as c, c.cursor() as cur:
        cur.execute("SELECT count(*) FROM sent_invites")
        return cur.fetchone()[0]


# Every change that outlasts a sign-out (routers/settings.CHANGE_REPORTS but
# the machine's: tests/test_host_channel_db, and the friend acts that let a
# stranger in, B-446), as a page asks it: what is made first under the token
# of now (a request, or the node's state set up: a callable naming the
# path's ids), its method, its path, its payload (sealed unless the route
# takes it plain), and whether it landed.
_ACTS = {
    "ai_key": (None, "PUT", "/api/settings/ai/key", {"api_key": API_KEY, "act": "page-1"}, True,
               lambda node, agents: _setting(node.dsn, "ai.api_key") is not None),
    "claude_signin": (None, "POST", "/api/settings/ai/claude/signin", {"act": "page-1"}, True,
                      lambda node, agents: bool(agents.started)),
    "claude_code": (("POST", "/api/settings/ai/claude/signin", {}), "POST", "/api/settings/ai/claude/signin/code",
                    {"code": CLAUDE_CODE}, True, lambda node, agents: bool(agents.pasted)),
    "codex_signin": (None, "POST", "/api/settings/ai/codex/signin", {"device": True, "act": "page-1"}, True,
                     lambda node, agents: bool(agents.started)),
    "codex_code": (("POST", "/api/settings/ai/codex/signin", {"device": True}), "POST",
                   "/api/settings/ai/codex/signin/code", {}, True, lambda node, agents: bool(agents.code_reads)),
    "email": (None, "PUT", "/api/p2p/account/email", {"email": "owner-b431@example.org", "act": "page-1"}, True,
              lambda node, agents: _email(node) != ""),
    "invite_link": (None, "POST", "/api/p2p/tokens", {"label": "club", "rights": ["can_message"], "act": "page-1"},
                    True, lambda node, agents: _tokens(node.dsn) != []),
    "invite_widened": (("POST", "/api/p2p/tokens", {"label": "plain", "rights": [], "max_uses": 2}), "PATCH",
                       "/api/p2p/tokens/{id}", {"rights": ["can_message"], "max_uses": 10, "act": "page-1"}, True,
                       lambda node, agents: _tokens(node.dsn) != [("plain", 2, [])]),
    "listenbrainz": (None, "PUT", "/api/profile/listenbrainz", {"token": LB_TOKEN, "submit": True, "act": "page-1"},
                     True, lambda node, agents: _setting(node.dsn, "listenbrainz.token") is not None),
    "listenbrainz_off": (("PUT", "/api/profile/listenbrainz", {"token": LB_TOKEN, "submit": True}), "DELETE",
                         "/api/profile/listenbrainz", None, False,
                         lambda node, agents: _setting(node.dsn, "listenbrainz.token") != LB_TOKEN),
    "terms": (None, "POST", "/api/settings/terms", _terms_now, False,
              lambda node, agents: _terms_accepted(node.dsn) != 0),
    "invite_by_email": (_an_invite_to_send, "POST", "/api/p2p/invite-by-email",
                        {"to_email": "stranger@example.net"}, False,
                        lambda node, agents: _invites_kept(node.dsn) != 0),
    "friend_add": (_no_contact, "POST", "/api/p2p/friends/add", {"invite_code": STRANGER_CODE}, True,
                   lambda node, agents: _contacts(node.dsn) != []),
    "friend_add_back": (_a_request, "POST", "/api/p2p/friend-requests/{id}/add", None, False,
                        lambda node, agents: _contacts(node.dsn) != []),
    "unblock": (_a_blocked_friend, "PATCH", "/api/p2p/friends/{id}", {"is_blocked": False}, False,
                lambda node, agents: _contacts(node.dsn) == [(STRANGER_CODE, False)]),
}


def _terms_accepted(dsn):
    with psycopg2.connect(dsn) as c, c.cursor() as cur:
        cur.execute("SELECT count(*) FROM terms_accepted")
        return cur.fetchone()[0]


@pytest.mark.parametrize("node", ["password"], indirect=True)
@pytest.mark.parametrize("act", list(_ACTS))
def test_a_change_whose_token_ended_past_the_door_is_refused_at_its_write(node, link_node, agents, listenbrainz,
                                                                          monkeypatch, act):
    """Each change that outlasts a sign-out, its token ended once the signing
    middleware let it through: refused at its write as a dead token is at
    the door (routers/auth.act_as_signer), nothing written, started or
    handed out, nothing said; then sent again, as the owner's page holding
    the new token sends it, it lands."""
    import auth_hmac
    import notary
    node = link_node
    first, method, path, payload, sealed, landed = _ACTS[act]
    with psycopg2.connect(node.dsn) as c, c.cursor() as cur:
        cur.execute("TRUNCATE terms_accepted")
    monkeypatch.setattr(notary, "wake", lambda reason: None)

    async def no_mapping(identity):                # the Worker's word on an address that landed
        return None
    monkeypatch.setattr(p2p, "_check_email_upgrade", no_mapping)
    if callable(first):
        path = path.format(**first(node, monkeypatch))
    elif first is not None:
        r, made = _send(node.client, *first)
        assert r.status_code == 200
        path = path.format(**made)
    agents.code_reads.clear()                     # the device code's reads from here on: the act's
    reports = _reports(node.dsn)
    if callable(payload):
        payload = payload()
    app = FastAPI()
    for module in (settings_router, p2p, profile_router):
        app.include_router(module.router)
    app.add_middleware(_EndsPastTheDoor)
    app.add_middleware(auth_hmac.HMACAuthMiddleware, secret_path=auth_hmac.secret_path())
    client = TestClient(app)

    def send():
        if payload is None:
            body = b""
        elif sealed:
            body = json.dumps(_seal(node.client, payload)[0]).encode()
        else:
            body = json.dumps(payload).encode()
        key = device_auth.current_token(auth_router._secret()).encode()
        return client.request(method, path, content=body, headers=_headers(method, path, body, key))
    r = send()
    assert (r.status_code, r.headers["x-sautium-auth-error"]) == (401, "bad-sig")
    assert not landed(node, agents)
    assert _reports(node.dsn) == reports                                  # nothing said
    assert _setting(node.dsn, "auth.token_epoch") == 1
    assert "ended while its body was read" not in node.caplog.text
    _no_secret_in(node, r.text)
    again = send()                                                        # the new token, past a door that lets it be
    assert again.status_code == 200, again.text
    assert landed(node, agents)


def _reports(dsn):
    with psycopg2.connect(dsn) as c, c.cursor() as cur:
        cur.execute("SELECT key, value::text FROM user_settings WHERE key LIKE 'change.%%' ORDER BY key")
        return cur.fetchall()


# -- an invite is decided under its token before it is sent (B-457) -----------

def _invites(dsn):
    with psycopg2.connect(dsn) as c, c.cursor() as cur:
        cur.execute("SELECT to_email, invite_id::text FROM sent_invites ORDER BY id")
        return cur.fetchall()


def _open_invite(dsn, invite_id) -> bool:
    from desktop.p2p import email_verify
    with psycopg2.connect(dsn) as c:
        return email_verify.is_open_invite(c, invite_id)


def _invite_client(node, monkeypatch, *ahead):
    """The P2P routes behind the signing middleware, `ahead` of the routes
    (between the door and the act), and a send of an invite to the
    stranger's address signed with the device token of now."""
    import auth_hmac
    _an_invite_to_send(node, monkeypatch)
    app = FastAPI()
    app.include_router(p2p.router)
    for middleware in ahead:
        app.add_middleware(middleware)
    app.add_middleware(auth_hmac.HMACAuthMiddleware, secret_path=auth_hmac.secret_path())
    client = TestClient(app)
    path, body = "/api/p2p/invite-by-email", json.dumps({"to_email": "stranger@example.net"}).encode()

    def send():
        key = device_auth.current_token(auth_router._secret()).encode()
        return client.post(path, content=body, headers=_headers("POST", path, body, key))
    return send


@pytest.mark.parametrize("node", ["password"], indirect=True)
def test_an_invite_whose_token_ended_before_its_reservation_sends_no_mail_and_its_resend_one(node, link_node,
                                                                                             monkeypatch):
    """The sign-out lands between the door and the invite's reservation: the
    reservation is refused with the door's 401, and nothing has left the
    node. The owner's page resends under its new token: one mail, and the
    invite it names is the node's. Before, the Worker's send came first: the
    refused invite had mailed already, and the resend mailed again."""
    send = _invite_client(link_node, monkeypatch, _EndsPastTheDoor)
    r = send()
    assert (r.status_code, r.headers["x-sautium-auth-error"]) == (401, "bad-sig")
    assert link_node.sent == [] and _invites(node.dsn) == []
    again = send()
    assert again.status_code == 200, again.text
    assert link_node.sent == ["/send-invite"]
    [(to, invite_id)] = _invites(node.dsn)
    assert to == "stranger@example.net" and _open_invite(node.dsn, invite_id)


@pytest.mark.parametrize("node", ["password"], indirect=True)
def test_an_invite_whose_token_ends_during_the_send_stands(node, link_node, monkeypatch):
    """The sign-out lands while the Worker sends: the invite was decided
    under a token of now, and stands as an act committed before a sign-out
    does — one mail, its id kept, no refusal for the page to resend."""
    send = _invite_client(link_node, monkeypatch)
    sends = p2p._worker_post

    async def signed_out_meanwhile(path, payload):
        await asyncio.to_thread(device_auth.bump_epoch)
        return await sends(path, payload)
    monkeypatch.setattr(p2p, "_worker_post", signed_out_meanwhile)
    r = send()
    assert r.status_code == 200, r.text
    assert link_node.sent == ["/send-invite"]
    [(_to, invite_id)] = _invites(node.dsn)
    assert _open_invite(node.dsn, invite_id)


class _Stopped(BaseException):
    """The process stopping: nothing after it runs, no handler of the
    route's catches it."""


@pytest.mark.parametrize("node", ["password"], indirect=True)
def test_an_invite_whose_process_stops_between_the_send_and_its_id_leaves_an_inert_row(node, monkeypatch):
    """The mail went out, and the process stopped before the Worker's id was
    written: the reservation stays with no id. It matches no acceptance —
    the first mail's link adds nobody here — and holds nothing back: the
    page said the node did not answer, and the owner's resend sends a mail
    whose invite is the node's."""
    _an_invite_to_send(node, monkeypatch)
    sends, mailed = p2p._worker_post, []

    async def mails_then_stops(path, payload):
        mailed.append((await sends(path, payload))["invite_id"])
        raise _Stopped()
    monkeypatch.setattr(p2p, "_worker_post", mails_then_stops)
    request = p2p.InviteByEmailRequest(to_email="stranger@example.net")
    host = SimpleNamespace(state=SimpleNamespace(signer="host"))
    with pytest.raises(_Stopped):
        asyncio.run(p2p.invite_by_email(host, request))
    assert node.sent == ["/send-invite"]
    assert _invites(node.dsn) == [("stranger@example.net", None)]
    assert not _open_invite(node.dsn, mailed[0])
    monkeypatch.setattr(p2p, "_worker_post", sends)
    assert asyncio.run(p2p.invite_by_email(host, request))["status"] == "sent"
    assert node.sent == ["/send-invite", "/send-invite"]
    (_first, (_to, invite_id)) = _invites(node.dsn)
    assert _invites(node.dsn)[0] == ("stranger@example.net", None)
    assert _open_invite(node.dsn, invite_id)


@pytest.mark.parametrize("node", ["password"], indirect=True)
@pytest.mark.parametrize("worker_says", ["busy", "refused", "unreachable", "no id"])
def test_an_invite_the_worker_refused_or_left_unanswered_takes_its_reservation_back(node, monkeypatch, worker_says):
    _an_invite_to_send(node, monkeypatch)
    from fastapi import HTTPException

    async def unsent(path, payload):
        if worker_says == "no id":
            return {"status": "sent"}
        raise HTTPException(status_code={"busy": 429, "refused": 400, "unreachable": 502}[worker_says],
                            detail=worker_says)
    monkeypatch.setattr(p2p, "_worker_post", unsent)
    with pytest.raises(HTTPException) as refused:
        asyncio.run(p2p.invite_by_email(SimpleNamespace(state=SimpleNamespace(signer="host")),
                                        p2p.InviteByEmailRequest(to_email="stranger@example.net")))
    assert refused.value.status_code == {"busy": 429, "refused": 400}.get(worker_says, 502)
    assert _invites(node.dsn) == []


# -- what a token started ends with it (AUTH-LOWS-3) ------------------------------

@pytest.mark.parametrize("node", ["password"], indirect=True)
def test_a_sign_in_under_way_at_a_sign_out_ends_said_on_the_ai_screen_and_as_no_change(node, link_node, codex,
                                                                                        monkeypatch):
    """B-443: a Codex device code read before Sign out › "All other devices"
    no longer signs the node in after it. The sign-in the old token started
    is ended at the sign-out — the CLI killed, its end said on the AI screen
    as the node's (`cancelled_by`), no change report, no support event of a
    failure. One started under the new token runs, and is said."""
    from desktop.p2p import diag_events
    monkeypatch.setenv("FAKE_CODEX_LOGIN", "wait")      # its code shown; the provider's page not yet used
    recorded = []
    monkeypatch.setattr(diag_events, "record", lambda conn, kind, data: recorded.append(kind))
    monkeypatch.setattr(settings_router, "_tell_library_streams", lambda agent: None)
    over, heard = threading.Event(), settings_router._signin_changed

    def ended(agent, snap):                             # the run's end, once the node has heard all of it
        heard(agent, snap)
        if not snap["running"]:
            over.set()
    monkeypatch.setattr(settings_router, "_signin_changed", ended)
    r, started = _signed(link_node, "/api/settings/ai/codex/signin", {"device": True, "act": "page-1"})
    assert r.status_code == 200 and started["running"]
    r, _ = _signed(link_node, "/api/auth/logout-all", {})
    assert r.status_code == 200
    assert over.wait(30)
    said = node.client.get("/api/settings/ai/codex/state").json()["signin"]
    assert {k: said[k] for k in ("running", "cancelled", "cancelled_by", "error", "completed")} == {
        "running": False, "cancelled": True, "cancelled_by": "sign_out", "error": None, "completed": False}
    assert _report(node, "change.signin.codex") is None
    assert "agent.signin_opened" in recorded             # and no failure of it kept for support
    assert not {"agent.signin_failed", "agent.signin_timeout"} & set(recorded)
    monkeypatch.setenv("FAKE_CODEX_LOGIN", "ok")
    over.clear()
    r, _ = _signed(link_node, "/api/settings/ai/codex/signin", {"device": True, "act": "page-2"})
    assert r.status_code == 200 and over.wait(30)
    assert codex_cli.signin_snapshot()["completed"]
    assert _report(node, "change.signin.codex")["data"]["act"] == _act("page-2")


@pytest.mark.parametrize("node", ["password"], indirect=True)
@pytest.mark.parametrize("spawned_by, ends", [("device", True), ("host", False)])
def test_a_sign_in_keeps_the_key_that_spawned_it_whoever_asks_for_it_again(node, link_node, codex, monkeypatch,
                                                                            spawned_by, ends):
    """A start while a sign-in runs answers that run, and the run keeps the
    key that spawned it: one a paired browser spawned ends at the sign-out
    though the launcher (the host's key) asked for it again meanwhile, and
    one the launcher spawned outlasts it — the host's key is ended by no
    change of the grant — though a browser asked for it again."""
    monkeypatch.setenv("FAKE_CODEX_LOGIN", "wait")
    monkeypatch.setattr(settings_router, "_tell_library_streams", lambda agent: None)
    over, heard = threading.Event(), settings_router._signin_changed

    def ended(agent, snap):
        heard(agent, snap)
        if not snap["running"]:
            over.set()
    monkeypatch.setattr(settings_router, "_signin_changed", ended)
    host = auth_router._secret()
    keys = {"device": None, "host": host}
    again = "host" if spawned_by == "device" else "device"
    r, first = _signed(link_node, "/api/settings/ai/codex/signin", {"device": True}, keys[spawned_by])
    assert r.status_code == 200 and first["running"]
    r, answered = _signed(link_node, "/api/settings/ai/codex/signin", {"device": True}, keys[again])
    assert r.status_code == 200 and answered["started_at"] == first["started_at"]
    r, _ = _signed(link_node, "/api/auth/logout-all", {})
    assert r.status_code == 200
    # Said before the sign-out answers: the run is ended by then, or never
    assert codex_cli.signin_snapshot()["cancelled_by"] == ("sign_out" if ends else None)
    if not ends:
        assert codex_cli.signin_snapshot()["running"]
        codex_cli.cancel_signin()
    assert over.wait(30)


@pytest.fixture
def lastfm_flow(link_node, monkeypatch):
    """The Last.fm flow's routes behind the signing middleware, over the
    node's database. The Worker's two connection routes are stood in for,
    and no call leaves the test: a page for every callback, a session for
    every token (`during` runs inside the exchange). The history walk and
    the scrobbles that a connection starts are recorded. `start()` is a
    paired browser's Connect, giving the nonce Last.fm sends back — the
    launcher's with `key` the host's. `read()` is a paired browser's read of
    /status. `back(nonce)` is the browser's return from Last.fm."""
    import auth_hmac
    import lastfm
    import lastfm_auth
    import lastfm_history
    import lastfm_scrobbles
    exchanged, connected = [], []

    class Worker:
        during = None

        def __init__(self, lane):
            pass

        def auth_url(self, callback):
            return "https://www.last.fm/api/auth/?" + urlencode({"cb": callback})

        def auth_session(self, token):
            exchanged.append(token)
            if Worker.during:
                Worker.during()
            return {"username": "listener", "sk": "sk-" + token, "ticket": "v1.ticket-" + token}
    monkeypatch.setattr(lastfm, "LastFmService", Worker)
    monkeypatch.setattr(lastfm, "held_back", lambda lane: None)
    monkeypatch.setattr(lastfm_history, "start", connected.append)
    monkeypatch.setattr(lastfm_scrobbles, "connected", lambda: connected.append("scrobbles"))
    monkeypatch.setattr(lastfm_auth, "_flow", None)
    monkeypatch.setattr(lastfm_auth, "_last_error", None)
    monkeypatch.setattr(lastfm_auth, "_account", {"username": None, "sk": None, "ticket": None})
    with psycopg2.connect(link_node.dsn) as c, c.cursor() as cur:
        cur.execute("DELETE FROM user_settings WHERE key LIKE 'lastfm.%%'")
    app = FastAPI()
    app.include_router(lastfm_auth.router)
    app.add_middleware(auth_hmac.HMACAuthMiddleware, secret_path=auth_hmac.secret_path())
    client = TestClient(app)

    def device():
        return device_auth.current_token(auth_router._secret()).encode()

    def start(key=None):
        body = json.dumps({"origin": "http://testserver"}).encode()
        r = client.post("/lastfm/auth/start", content=body,
                        headers=_headers("POST", "/lastfm/auth/start", body, key or device()))
        assert r.status_code == 200, r.text
        return parse_qs(urlsplit(r.json()["auth_url"]).query)["cb"][0].rsplit("/", 1)[1]

    def read():
        r = client.get("/lastfm/auth/status", headers=_headers("GET", "/lastfm/auth/status", b"", device()))
        assert r.status_code == 200, r.text
        return r.text

    def back(nonce):
        return client.get(f"/lastfm/auth/callback/{nonce}", params={"token": "granted"})
    yield SimpleNamespace(start=start, read=read, back=back, worker=Worker, exchanged=exchanged,
                          connected=connected, status=lastfm_auth.status)
    if lastfm_auth._flow is not None:
        lastfm_auth._flow.deadline.cancel()


def _lastfm_rows(dsn):
    with psycopg2.connect(dsn) as c, c.cursor() as cur:
        cur.execute("SELECT key, value FROM user_settings WHERE key LIKE 'lastfm.%%' ORDER BY key")
        return cur.fetchall()


_LINK_EXPIRED = "This authorisation link has expired. Return to Sautium and start again."


@pytest.mark.parametrize("node", ["password"], indirect=True)
def test_a_lastfm_link_whose_token_was_signed_out_is_refused_and_links_nothing(node, lastfm_flow, link_node):
    """B-444: a device about to be signed out starts Connect Last.fm, Sign
    out › "All other devices" lands, and Last.fm sends a browser back on the
    nonce: the flow ended with the token that started it, so the page says
    the link expired, the Worker's connection is never asked, and nothing is
    kept. The sheet that waited reads "expired". Under the token of now the
    same flow links as before."""
    nonce = lastfm_flow.start()
    r, _ = _signed(link_node, "/api/auth/logout-all", {})
    assert r.status_code == 200
    page = lastfm_flow.back(nonce)
    assert page.status_code == 400 and _LINK_EXPIRED in page.text
    assert lastfm_flow.exchanged == [] and _lastfm_rows(node.dsn) == [] and lastfm_flow.connected == []
    assert lastfm_flow.status()["error"] == "The Last.fm page expired."
    page = lastfm_flow.back(lastfm_flow.start())
    assert page.status_code == 200 and "<b>listener</b>" in page.text
    assert _lastfm_rows(node.dsn) == [("lastfm.session_key", "sk-granted"), ("lastfm.ticket", "v1.ticket-granted"),
                                      ("lastfm.username", "listener")]
    assert lastfm_flow.connected == ["connected", "scrobbles"]


@pytest.mark.parametrize("node", ["password"], indirect=True)
def test_a_lastfm_link_whose_token_is_signed_out_during_its_exchange_is_refused_at_its_write(node, lastfm_flow):
    """The sign-out lands while the callback turns Last.fm's token into a
    session (the flow mid-exchange is the exchange's to end): the session is
    kept only under the token that started the flow, so nothing is kept,
    and the page says the link expired."""
    nonce = lastfm_flow.start()
    lastfm_flow.worker.during = device_auth.bump_epoch
    page = lastfm_flow.back(nonce)
    assert page.status_code == 400 and _LINK_EXPIRED in page.text
    assert lastfm_flow.exchanged == ["granted"] and _lastfm_rows(node.dsn) == [] and lastfm_flow.connected == []
    assert lastfm_flow.status() == {**lastfm_flow.status(), "pending": False, "authorized": False,
                                    "error": "The Last.fm page expired."}


@pytest.mark.parametrize("node", ["password"], indirect=True)
def test_a_lastfm_link_the_hosts_key_started_outlasts_a_sign_out_and_no_reader_is_told_its_nonce(node, lastfm_flow,
                                                                                                link_node):
    """A flow the host's own key started is one no change of the grant
    ends: it outlasts Sign out › "All other devices" and links. Its nonce is
    the starter's alone. /status, which every paired
    browser reads, named the flow's page and with it the nonce: a device
    that read it while paired could finish, after its sign-out, a flow that
    no sign-out ends, and link the node to a Last.fm account of its choosing."""
    nonce = lastfm_flow.start(key=auth_router._secret())
    assert nonce not in lastfm_flow.read()
    r, _ = _signed(link_node, "/api/auth/logout-all", {})
    assert r.status_code == 200
    page = lastfm_flow.back(nonce)
    assert page.status_code == 200 and "<b>listener</b>" in page.text
    assert [k for k, _v in _lastfm_rows(node.dsn)] == ["lastfm.session_key", "lastfm.ticket", "lastfm.username"]


# -- a chat turn ends with the token that started it (B-456) ----------------------

TURN_ENDED = "Sign out › All other devices ended this reply. Ask again."
ASKED = "Find me something"
# Longer than what the blocks filter holds back for its marker, so some of it
# streams before the turn's end
SAID = "Looking through the library for you"

# A stand-in for both agent CLIs' chat turn: it starts a server of its own (as
# the CLI starts the assistant's MCP server; in a process group of its own,
# which codex gives each), names both processes, says its
# first words (SAID) — with FAKE_DONE, its turn's completion too, with
# FAKE_FAILED its failure — and stays
FAKE_TURN = r"""
import json, os, subprocess, sys, time

args = sys.argv[1:]
if "--help" in args:
    sys.exit(0)
if args[:2] == ["login", "status"]:
    print("Logged in using ChatGPT", file=sys.stderr)
    sys.exit(0)
server = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], process_group=0)
with open(os.environ["FAKE_TURN_PIDS"], "w", encoding="utf-8") as f:
    f.write(f"{os.getpid()} {server.pid}")
if args[:1] == ["exec"]:
    said = [{"type": "thread.started", "thread_id": "t-1"},
            {"type": "item.updated", "item": {"id": "i-1", "type": "agent_message", "text": os.environ["FAKE_SAID"]}}]
else:
    said = [{"type": "system", "subtype": "init", "session_id": "s-1", "mcp_servers": [], "tools": []},
            {"type": "stream_event", "event": {"type": "content_block_delta", "index": 0,
                                                "delta": {"type": "text_delta", "text": os.environ["FAKE_SAID"]}}}]
if os.environ.get("FAKE_DONE"):
    said.append({"type": "turn.completed", "usage": {}} if args[:1] == ["exec"] else
                {"type": "result", "subtype": "success", "is_error": False, "session_id": "s-1",
                 "result": os.environ["FAKE_SAID"]})
if os.environ.get("FAKE_FAILED"):
    said.append({"type": "turn.failed", "error": {"message": os.environ["FAKE_FAILED"]}})
for event in said:
    print(json.dumps(event), flush=True)
time.sleep(60)
"""


@pytest.fixture
def chat_turn(link_node, monkeypatch):
    """The chat's routes behind the signing middleware, a chat session of
    their own, and what a turn leaves recorded: every event its run
    published (`spoke` once it said a word), the support events, the title
    calls, and `over` once its run left the record. `sender(*ahead)` (`ahead`
    between the door and the routes) gives `send(provider, key)`: the
    question asked in the session, signed with `key` — the device token of
    now unless given — its stream read to its end. `offer(name, provider)`:
    the one provider registered."""
    import auth_hmac
    import providers
    from desktop.p2p import diag_events
    from routers import chat
    with psycopg2.connect(link_node.dsn) as c, c.cursor() as cur:
        cur.execute("INSERT INTO chat_sessions (title) VALUES (NULL) RETURNING id")
        session_id = cur.fetchone()[0]
    published, recorded, titled = [], [], []
    spoke, over = threading.Event(), threading.Event()
    publish, left = chat._LiveRun.publish, chat._turn_ended

    def kept(run, sse):
        published.append(sse)
        if sse.startswith("event: delta"):
            spoke.set()
        publish(run, sse)

    def leaves(sid):
        left(sid)
        over.set()
    monkeypatch.setattr(chat._LiveRun, "publish", kept)
    monkeypatch.setattr(chat, "_turn_ended", leaves)
    monkeypatch.setattr(diag_events, "record", lambda conn, kind, data: recorded.append(kind))
    monkeypatch.setattr(chat, "_generate_session_title", lambda *a: titled.append(a[0]) and None)

    def offer(name, provider):
        monkeypatch.setattr(providers, "available_providers", lambda: [{"id": name, "name": name, "models": []}])
        monkeypatch.setattr(providers, "get_provider", lambda asked: provider if asked == name else None)

    def sender(*ahead):
        app = FastAPI()
        app.include_router(chat.router)
        for middleware in ahead:
            app.add_middleware(middleware)
        app.add_middleware(auth_hmac.HMACAuthMiddleware, secret_path=auth_hmac.secret_path())
        client = TestClient(app)
        path = f"/api/chat/sessions/{session_id}/messages"

        def send(provider, key=None):
            over.clear()
            body = json.dumps({"message": ASKED, "provider": provider}).encode()
            key = key or device_auth.current_token(auth_router._secret()).encode()
            return client.post(path, content=body, headers=_headers("POST", path, body, key))
        return send

    def messages():
        with psycopg2.connect(link_node.dsn) as c, c.cursor() as cur:
            cur.execute("SELECT role, content FROM chat_messages WHERE session_id = %s ORDER BY id", (session_id,))
            return cur.fetchall()

    def done():
        [data] = [json.loads(sse.split("data: ", 1)[1]) for sse in published if sse.startswith("event: done")]
        return data
    def agent_session(agent):
        with psycopg2.connect(link_node.dsn) as c, c.cursor() as cur:
            cur.execute("SELECT claude_session_id, codex_thread_id FROM chat_sessions WHERE id = %s", (session_id,))
            claude_sid, thread_id = cur.fetchone()
            return claude_sid if agent == "claude_code" else thread_id
    return SimpleNamespace(sender=sender, offer=offer, messages=messages, done=done, agent_session=agent_session,
                           spoke=spoke, over=over, recorded=recorded, titled=titled)


class _TurnProcesses:
    """The stand-in CLI's processes (FAKE_TURN), each held by a pidfd from
    the moment its pid is read: a wait on its end and the kill at the
    test's end reach that process, never a pid used again."""

    def __init__(self, path):
        self.path, self.fds = path, []

    def read(self) -> list:
        self.fds = [os.pidfd_open(int(pid)) for pid in self.path.read_text().split()]
        return self.fds

    def ended(self, fd: int, within: float) -> bool:
        """Whether the process ended (one not yet reaped counts), waiting
        up to `within` seconds for its end."""
        import select
        return bool(select.select([fd], [], [], within)[0])


def _stand_in_turns(chat_turn, tmp_path, monkeypatch, agent):
    """The chat's one provider `agent`, its CLI the stand-in (FAKE_TURN)."""
    import claude_code_runner as runner
    import codex_runner
    from providers.claude_code import ClaudeCodeProvider
    from providers.codex import CodexProvider
    from test_agent_signin import _script
    exe = _script(tmp_path / "agent-turn", FAKE_TURN)
    monkeypatch.setattr(runner, "_resolve_claude_executable", lambda: str(exe))
    monkeypatch.setattr(runner, "spawn_kwargs", lambda env: {"env": env})
    monkeypatch.setattr(runner, "agent_workdir", lambda name: tmp_path)
    monkeypatch.setattr(claude_code, "auth", claude_code.AgentAuth("Claude Code", claude_code._cli_status))
    monkeypatch.setattr(codex_cli, "get_codex_executable", lambda: exe)
    for module in (runner, codex_runner):
        monkeypatch.setattr(module, "library_turn", contextlib.nullcontext)
    chat_turn.offer(agent, ClaudeCodeProvider() if agent == "claude_code" else CodexProvider())


@pytest.fixture
def turn_processes(tmp_path, monkeypatch):
    """The stand-in CLI's processes; any still running at the test's end is
    killed there, so no turn of a failed test speaks into the next one."""
    from desktop import agent_login
    held = _TurnProcesses(tmp_path / "pids")
    # what the stand-in is told, past the list every agent CLI starts with
    monkeypatch.setattr(agent_login, "_AGENT_ENV_FAMILIES", (*agent_login._AGENT_ENV_FAMILIES, "FAKE_"))
    monkeypatch.setenv("FAKE_TURN_PIDS", str(held.path))
    monkeypatch.setenv("FAKE_SAID", SAID)
    yield held
    if not held.fds and held.path.exists():
        for pid in held.path.read_text().split():
            with contextlib.suppress(ProcessLookupError):
                held.fds.append(os.pidfd_open(int(pid)))
    for fd in held.fds:
        with contextlib.suppress(ProcessLookupError):
            signal.pidfd_send_signal(fd, signal.SIGKILL)
        os.close(fd)


@pytest.mark.parametrize("node", ["password"], indirect=True)
@pytest.mark.parametrize("provider", ["anthropic", "openai"])
@pytest.mark.parametrize("signer", ["device", "host"])
def test_an_api_turn_whose_token_is_signed_out_stops_before_its_next_tool_and_model_call(
        node, link_node, chat_turn, monkeypatch, provider, signer):
    """B-456: Sign out › "All other devices" lands while the turn a device
    started runs its first tool: that tool completes (a request already
    sent), and the turn asks for nothing more — not the second tool the
    model asked for in the same answer, not the model again. Its reply keeps
    what it said, its last paragraph the end's words, which its `done`
    carries as the stream says a provider's failure; no failure is kept for
    support and no title is asked for. Every paired browser holds the one
    token, so it is the owner's own turn as well. One the host's key started
    is ended by no change and runs to its end. Before, a turn a signed-out
    device started ran to its end, its tools included: what it asked the
    assistant to do still happened."""
    import tools.executor
    from providers.anthropic_provider import AnthropicProvider
    from providers.openai_provider import OpenAIProvider
    from tests.fake_model_api import FakeModelApi
    ran, signed_out = [], []

    def tool(name, args):
        ran.append(args["note"])
        if len(ran) == 1:
            r, _ = _signed(link_node, "/api/auth/logout-all", {})
            signed_out.append(r.status_code)
        return "{}"
    monkeypatch.setattr(tools.executor, "execute_tool", tool)
    script = [{"text": "Looking.", "tools": [{"tool": "search_tracks", "input": {"note": "first"}},
                                             {"tool": "search_tracks", "input": {"note": "second"}}]},
              {"text": " Found it."}]
    with FakeModelApi(script) as api:
        if provider == "anthropic":
            monkeypatch.setenv("ANTHROPIC_BASE_URL", api.url)
            chat_turn.offer(provider, AnthropicProvider(api_key="test-key"))
        else:
            chat_turn.offer(provider, OpenAIProvider(api_key="test-key", base_url=f"{api.url}/v1"))
        r = chat_turn.sender()(provider, None if signer == "device" else auth_router._secret())
        assert r.status_code == 200, r.text
        assert chat_turn.over.wait(30)
        asked = len(api.requests)
    assert signed_out == [200]
    if signer == "device":
        assert (ran, asked) == (["first"], 1)
        assert chat_turn.messages() == [("user", ASKED), ("assistant", f"Looking.\n\n— {TURN_ENDED}")]
        assert chat_turn.done()["provider_error"] == TURN_ENDED
        assert chat_turn.titled == []
    else:
        assert (ran, asked) == (["first", "second"], 2)
        assert chat_turn.messages() == [("user", ASKED), ("assistant", "Looking. Found it.")]
        assert "provider_error" not in chat_turn.done()
        assert chat_turn.titled == [ASKED]
    assert "chat.error" not in chat_turn.recorded


@pytest.mark.skipif(not sys.platform.startswith("linux"),
                    reason="a session, the POSIX half of the kill; pidfds are Linux's")
@pytest.mark.parametrize("node", ["password"], indirect=True)
@pytest.mark.parametrize("agent, completed", [("claude_code", False), ("claude_code", True), ("codex", False)])
def test_a_cli_turn_whose_token_is_signed_out_ends_with_every_process_it_started(
        node, link_node, chat_turn, codex, turn_processes, tmp_path, monkeypatch, agent, completed):
    """B-456: the CLI's turn under way at Sign out › "All other devices" is
    killed with the whole of what it started — the assistant's MCP server
    among it, whose tools reach the backend under the host's key, which no
    sign-out ends — and its reply keeps the words it had said, then the
    end's words. Before, the CLI ran on, and its server with it. A turn that
    had completed (its result said, the CLI not yet gone) is killed as well,
    and is a reply as any other: its session kept, its title asked for. (A
    completed Codex turn has ended by then: the next test.)"""
    if completed:
        monkeypatch.setenv("FAKE_DONE", "1")
    _stand_in_turns(chat_turn, tmp_path, monkeypatch, agent)
    send, answered = chat_turn.sender(), []
    reply = threading.Thread(target=lambda: answered.append(send(agent)))
    reply.start()
    assert chat_turn.spoke.wait(30)
    processes = turn_processes.read()
    assert not any(turn_processes.ended(fd, 0) for fd in processes)
    r, _ = _signed(link_node, "/api/auth/logout-all", {})
    assert r.status_code == 200
    assert chat_turn.over.wait(30)
    reply.join(30)
    assert answered[0].status_code == 200
    assert all(turn_processes.ended(fd, 10) for fd in processes)
    assert "chat.error" not in chat_turn.recorded
    if completed:
        assert chat_turn.messages() == [("user", ASKED), ("assistant", SAID)]
        assert "provider_error" not in chat_turn.done() and chat_turn.titled == [ASKED]
        assert chat_turn.agent_session(agent) == "s-1"
    else:
        assert chat_turn.messages() == [("user", ASKED), ("assistant", f"{SAID}\n\n— {TURN_ENDED}")]
        assert chat_turn.done()["provider_error"] == TURN_ENDED and chat_turn.titled == []


@pytest.mark.skipif(not sys.platform.startswith("linux"),
                    reason="a session, the POSIX half of the kill; pidfds are Linux's")
@pytest.mark.parametrize("node", ["password"], indirect=True)
@pytest.mark.parametrize("failure", [None, "the model would not have it"])
def test_a_codex_turn_ends_with_every_process_it_started_at_its_last_word(
        node, link_node, chat_turn, codex, turn_processes, tmp_path, monkeypatch, failure):
    """Codex 0.178 stays 2 s after its turn's last word, waiting for its
    servers (AGENT-BUMP-2); this stand-in stays a minute. The runner ends it
    there, its server with it, and no one's sign-out did: a completed turn
    is a reply as any other, a failed one says its failure, and the chat
    keeps the thread of both."""
    monkeypatch.setenv("FAKE_FAILED" if failure else "FAKE_DONE", failure or "1")
    _stand_in_turns(chat_turn, tmp_path, monkeypatch, "codex")
    r = chat_turn.sender()("codex")
    assert r.status_code == 200, r.text
    assert chat_turn.over.wait(30)
    for pid in map(int, turn_processes.path.read_text().split()):
        with contextlib.suppress(ProcessLookupError):         # gone, and waited for
            turn_processes.fds.append(os.pidfd_open(pid))
    assert all(turn_processes.ended(fd, 10) for fd in turn_processes.fds)
    assert chat_turn.agent_session("codex") == "t-1"
    if failure:
        assert chat_turn.done()["provider_error"] == failure and chat_turn.titled == []
    else:
        assert chat_turn.messages() == [("user", ASKED), ("assistant", SAID)]
        assert "provider_error" not in chat_turn.done() and chat_turn.titled == [ASKED]


@pytest.mark.parametrize("node", ["password"], indirect=True)
def test_a_provider_that_cannot_stop_midway_answers_its_one_step_whole(node, link_node, chat_turn, monkeypatch):
    """A provider that asks its model once, the whole answer at once, has no
    step at which to stop: a sign-out during its call ends nothing of it,
    and its answer is the reply as any other, not said ended."""
    from providers.base import BaseProvider, StreamDone, TextDelta

    class OneStep(BaseProvider):
        name, display_name = "one-step", "One step"

        def chat_stream(self, message, history=None, system_prompt="", model=None, turn=None):
            r, _ = _signed(link_node, "/api/auth/logout-all", {})
            assert r.status_code == 200
            yield TextDelta(text=SAID)
            yield StreamDone(model="m", provider=self.name)

        def models(self):
            return ["m"]

        def complete(self, prompt, system_prompt, model=None, timeout=60):
            raise AssertionError("no one-shot call in a turn")
    chat_turn.offer("one-step", OneStep())
    r = chat_turn.sender()("one-step")
    assert r.status_code == 200, r.text
    assert chat_turn.over.wait(30)
    assert chat_turn.messages() == [("user", ASKED), ("assistant", SAID)]
    assert "provider_error" not in chat_turn.done()


@pytest.mark.parametrize("node", ["password"], indirect=True)
def test_a_turn_whose_token_ended_on_its_way_in_is_refused_and_writes_nothing(node, link_node, chat_turn,
                                                                              monkeypatch):
    """The sign-out lands between the door and the turn's place in the
    record of turns under way, where no sign-out would find it: the turn is
    asked its token once it is there, and refused with the door's 401 —
    nothing written, the model never asked, no turn left in the record. The
    owner's page sends it again under its new token, and that one runs."""
    from providers.anthropic_provider import AnthropicProvider
    from routers import chat
    from tests.fake_model_api import FakeModelApi
    with FakeModelApi([{"text": "Here."}]) as api:
        monkeypatch.setenv("ANTHROPIC_BASE_URL", api.url)
        chat_turn.offer("anthropic", AnthropicProvider(api_key="test-key"))
        send = chat_turn.sender(_EndsPastTheDoor)
        r = send("anthropic")
        assert (r.status_code, r.headers["x-sautium-auth-error"]) == (401, "bad-sig")
        assert chat_turn.messages() == [] and api.requests == [] and chat._active_runs == {}
        again = send("anthropic")
        assert again.status_code == 200, again.text
        assert chat_turn.over.wait(30)
    assert chat_turn.messages() == [("user", ASKED), ("assistant", "Here.")]


# -- the links' own record of what they minted (B-427 F3) -------------------------

@pytest.mark.parametrize("node", ["anonymous"], indirect=True)
def test_more_opens_of_add_a_device_than_the_hosts_record_keeps_leave_the_hosts_codes_alone(node, link_node,
                                                                                            monkeypatch):
    """Every open of Add a device makes a link. In one record with the
    host's codes, _MINTED_KEEP opens pushed the host's older codes out, and
    an expired QR's code was then told as a guess. The links have a record
    of their own: after _MINTED_KEEP + 1 opens, the host's expired code is
    still no guess, and the host's record holds the host's code alone. The
    links' record keeps its newest _LINKS_KEEP, so a link older than that is
    told. A restart reads both records back. The opens go through the act
    the route runs (mint_link, under the token of now), the last through
    the signed route itself: a thousand round trips through the box would
    take half a minute and test the box no further."""
    node = link_node
    expired = device_auth.issue_pin()
    monkeypatch.setattr(device_auth, "_pin", None)                      # its minutes ran out
    secret = auth_router._secret()
    token_digest = hashlib.sha256(device_auth.current_token(secret).encode()).digest()
    codes = [device_auth.mint_link(secret, token_digest)["code"] for _ in range(device_auth._MINTED_KEEP)]
    codes.append(_make_link(node)[1])
    assert _pair(node, expired) == (401, None)
    assert _setting(node.dsn, device_auth.PIN_FAILURES_KEY) is None
    with psycopg2.connect(node.dsn) as c, c.cursor() as cur:
        cur.execute("SELECT digest FROM pairing_codes")
        assert [bytes(d) for d, in cur.fetchall()] == [device_auth._digest(expired)]
        cur.execute("SELECT count(*) FROM sign_in_link_codes")
        assert cur.fetchone()[0] == device_auth._LINKS_KEEP
    device_auth._minted.clear()                                         # the restart: a new process
    device_auth._links_minted.clear()
    device_auth._load_minted()
    assert list(device_auth._minted) == [device_auth._digest(expired)]
    assert list(device_auth._links_minted) == [device_auth._digest(c) for c in codes[-device_auth._LINKS_KEEP:]]
    assert _pair(node, expired) == (401, None)
    assert _pair(node, codes[-2]) == (401, None)                        # replaced: no guess
    assert _setting(node.dsn, device_auth.PIN_FAILURES_KEY) is None
    assert _pair(node, codes[0]) == (401, None)                         # past the links' keep: told
    assert _setting(node.dsn, device_auth.PIN_FAILURES_KEY)["count"] == 1
