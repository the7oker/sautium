"""The node's side of the host agent (backend/host_channel.py,
backend/routers/host.py) on a real database: a request is an empty file of
the verb's name and a row's asked_at; the answer is taken only under the
channel's key, behind the node's own door, on its one path; a page reads it
and is woken."""

import asyncio
import hashlib
import json
import secrets
import select
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import psycopg2
import psycopg2.pool
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))

import auth_hmac  # noqa: E402
import device_auth  # noqa: E402
import host_channel  # noqa: E402

KEY = "cd" * 32
SECRET = b"s" * 64
GRANT = (0, "host-channel-account")                     # device_auth._grant: the epoch, the account's id
TOKEN = device_auth.token_of(SECRET, GRANT)


@pytest.fixture
def node(scratch_dsn, tmp_path, monkeypatch):
    import db_pool
    from routers import host, settings as settings_router
    pool = psycopg2.pool.ThreadedConnectionPool(1, 3, dsn=scratch_dsn, options="-c timezone=UTC")
    monkeypatch.setattr(db_pool, "_pool", pool)
    conn = psycopg2.connect(scratch_dsn)
    conn.autocommit = True
    conn.cursor().execute("TRUNCATE host_requests")
    requests = tmp_path / "requests"
    requests.mkdir()
    monkeypatch.setattr(host_channel, "REQUESTS_DIR", requests)
    monkeypatch.setattr(host_channel, "_KEY", KEY.encode())
    woken = []
    monkeypatch.setattr(settings_router, "notify_library_subscribers", lambda: woken.append("wake"))
    told = settings_router._tell_library_streams

    def tell(kind):
        woken.append(kind)
        told(kind)
    monkeypatch.setattr(settings_router, "_tell_library_streams", tell)
    from routers import auth as auth_router
    monkeypatch.setattr(device_auth, "_grant", lambda: GRANT)
    monkeypatch.setattr(auth_router, "_secret", lambda: SECRET)
    app = FastAPI()
    app.include_router(host.router)
    door = auth_hmac.HMACAuthMiddleware(app, tmp_path / ".api_secret")
    monkeypatch.setattr(door, "_get_secret", lambda: SECRET)
    client = TestClient(door, base_url="http://127.0.0.1:8800")
    yield client, requests, conn, woken
    conn.close()
    pool.closeall()


def _signed(client, path: str, body: dict, key: bytes):
    raw = json.dumps(body).encode()
    ts, nonce = str(int(time.time())), secrets.token_hex(16)
    sig = auth_hmac.sign(key, "POST", path, ts, raw, nonce)
    return client.post(path, content=raw, headers={
        "Content-Type": "application/json", "X-Sautium-Ts": ts, "X-Sautium-Nonce": nonce,
        "X-Sautium-Body-Sha256": hashlib.sha256(raw).hexdigest(), "X-Sautium-Sig": sig})


def test_a_request_is_an_empty_file_of_the_verbs_name_and_a_row(node):
    client, requests, conn, woken = node
    response = _signed(client, "/api/host/update", {}, TOKEN.encode())
    assert response.status_code == 200, response.text
    assert [(p.name, p.read_bytes()) for p in requests.iterdir()] == [("update", b"")]
    assert _signed(client, "/api/host/update", {}, TOKEN.encode()).status_code == 200
    assert [p.name for p in requests.iterdir()] == ["update"]
    with conn.cursor() as cur:
        cur.execute("SELECT verb::text, asked_at IS NOT NULL, outcome FROM host_requests")
        assert cur.fetchall() == [("update", True, None)]
    assert woken[:2] == ["wake", "host"]           # This machine reads the host's side at `host`, not every wake
    assert _signed(client, "/api/host/shutdown", {}, TOKEN.encode()).status_code == 404
    assert [p.name for p in requests.iterdir()] == ["update"]


def test_a_node_without_an_agent_says_so_and_writes_nothing(node, monkeypatch):
    client, requests, conn, _ = node
    monkeypatch.setattr(host_channel, "_KEY", None)
    assert _signed(client, "/api/host/check", {}, TOKEN.encode()).status_code == 409
    assert list(requests.iterdir()) == []
    state = client.get("/api/host", headers=_get_headers("/api/host"))
    from routers import host as host_router
    assert state.json() == {"available": False, "run": host_router._RUN, "requests": {}, "offered": None,
                            "update_plan": None, "machine": None}
    assert len(host_router._RUN) == 16                # this process's run: another after a restart


def _get_headers(path: str) -> dict:
    ts, nonce = str(int(time.time())), secrets.token_hex(16)
    return {"X-Sautium-Ts": ts, "X-Sautium-Nonce": nonce,
            "X-Sautium-Sig": auth_hmac.sign(TOKEN.encode(), "GET", path, ts, b"", nonce)}


def test_the_answer_is_taken_under_the_channels_key_alone(node):
    client, _, conn, woken = node
    answer = {"verb": "check", "outcome": "offered", "detail": "Sautium 0.3.0 is available",
              "release": "v0.3.0", "report": None}
    for key in (TOKEN.encode(), SECRET, b"e" * 64):
        assert _signed(client, host_channel.ANSWER_PATH, answer, key).status_code == 401
    assert _signed(client, host_channel.ANSWER_PATH, answer, KEY.encode()).status_code == 200
    state = client.get("/api/host", headers=_get_headers("/api/host")).json()
    assert state["available"] is True
    check = state["requests"]["check"]
    assert (check["outcome"], check["release"], check["has_report"]) == ("offered", "v0.3.0", False)
    assert woken == ["wake", "host"]
    # the channel's key signs nothing else
    assert _signed(client, "/api/host/update", {}, KEY.encode()).status_code == 401


def test_an_answer_with_no_such_outcome_for_its_verb_is_refused(node):
    client, _, _, _ = node
    for verb, outcome in (("check", "updated"), ("diagnostics", "offered"), ("reboot", "updated"),
                          ("shutdown", "done")):
        response = _signed(client, host_channel.ANSWER_PATH,
                           {"verb": verb, "outcome": outcome, "detail": ""}, KEY.encode())
        assert response.status_code == 422, (verb, outcome)


def test_the_diagnostics_report_stays_until_a_new_one_is_made(node):
    client, _, _, _ = node
    report = "== versions\nLinux 6.18\n"
    assert _signed(client, host_channel.ANSWER_PATH, {"verb": "diagnostics", "outcome": "done",
                                                      "detail": "made", "report": report},
                   KEY.encode()).status_code == 200
    assert _signed(client, host_channel.ANSWER_PATH, {"verb": "diagnostics", "outcome": "floor",
                                                      "detail": "made 3 s ago"}, KEY.encode()).status_code == 200
    got = client.get("/api/host/diagnostics/report", headers=_get_headers("/api/host/diagnostics/report"))
    assert got.json()["report"] == report
    state = client.get("/api/host", headers=_get_headers("/api/host")).json()["requests"]["diagnostics"]
    assert (state["outcome"], state["has_report"]) == ("floor", True)


def test_a_request_never_follows_a_link_the_folder_holds(node, tmp_path):
    client, requests, _, _ = node
    target = tmp_path / "elsewhere"
    target.write_text("kept\n")
    (requests / "check").symlink_to(target)
    with pytest.raises(OSError):
        host_channel.ask("check")
    assert target.read_text() == "kept\n"


def test_the_channels_key_is_read_once_and_no_child_inherits_it(monkeypatch):
    """Read at import; the lifespan then drops it from the environment
    (serving.hold_secrets), and the node still verifies answers with it."""
    import importlib
    import config
    assert "SAUTIUM_HOST_CHANNEL_KEY" in config.SECRET_ENV
    monkeypatch.setenv("SAUTIUM_HOST_CHANNEL_KEY", KEY)
    fresh = importlib.reload(host_channel)
    try:
        monkeypatch.delenv("SAUTIUM_HOST_CHANNEL_KEY")
        assert fresh.channel_key() == KEY.encode()
    finally:
        monkeypatch.undo()
        importlib.reload(host_channel)


# -- HQPlayer on this machine (HQP-SERVICE-1) ----------------------------------

def _hqp_report(active="active", log="off", at=1.0):
    return json.dumps({"v": 1, "at": at, "answering": True, "binary": "/usr/bin/hqplayer6desktop",
                       "cards": [{"id": "Standa", "name": "USB-Audio - Cyan 2"}, {"id": "bad id!", "name": "x"}],
                       "unit": {"name": "hqplayer-desktop.service", "made": False, "loaded": True,
                                "runs_hqplayer": True, "active": active, "sub": "running", "result": "success",
                                "boot": "disabled"},
                       "settings": {"log": log, "alsa-device": "Standa-0", "output": "alsa",
                                    "network": "<script>", "volume-limit": "9"}})


def test_hqplayers_settings_are_left_as_one_name_a_batch(node):
    client, requests, conn, _ = node
    response = _signed(client, "/api/host/hqplayer-set",
                       {"settings": {"log": "on", "alsa-device": "Standa-0"}}, TOKEN.encode())
    assert response.status_code == 200, response.text
    # one request a batch: the agent takes it whole or at its next run, never a part (HQP-HERE-2 O1)
    assert [p.name for p in requests.iterdir()] == ["hqplayer-set.log.on.alsa-device.Standa-0"]
    with conn.cursor() as cur:
        cur.execute("SELECT verb::text FROM host_requests")
        assert cur.fetchall() == [("hqplayer-set",)]
    for bad in ({"volume-limit": "0"}, {"log": "maybe"}, {"start-filter": "67"}, {"alsa-device": "Standa-\u0663"}, {"alsa-device": "a/b-0"}, {"alsa-device": "Standa"}, {}):
        assert _signed(client, "/api/host/hqplayer-set", {"settings": bad}, TOKEN.encode()).status_code == 422, bad
    assert len(list(requests.iterdir())) == 1
    # The settings' bare verb is no request of its own: names alone carry them
    assert _signed(client, "/api/host/hqplayer-start", {}, TOKEN.encode()).status_code == 200
    names = {p.name for p in requests.iterdir()}
    assert "hqplayer-start" in names and "hqplayer-set" not in names
    with pytest.raises(ValueError):
        host_channel.ask("hqplayer-set")


def test_the_start_settings_are_left_as_names_read_off_hqplayer(node, monkeypatch):
    """B-305 item 1: what HQPlayer plays with, read off it by the node,
    asked of the agent as `hqplayer-set` names; a selection that cannot be
    read is said and asks nothing."""
    client, requests, conn, _ = node
    import hqp_here
    monkeypatch.setattr(hqp_here, "remember_dsp", lambda: None)
    monkeypatch.setattr(hqp_here, "start_settings", lambda: {"start-mode": "0", "start-filter": "67"})
    response = _signed(client, "/api/host/hqplayer-start-settings", {}, TOKEN.encode())
    assert response.status_code == 200, response.text
    assert [p.name for p in requests.iterdir()] == ["hqplayer-set.start-mode.0.start-filter.67"]
    with conn.cursor() as cur:
        cur.execute("SELECT verb::text FROM host_requests")
        assert cur.fetchall() == [("hqplayer-set",)]
    for p in requests.iterdir():
        p.unlink()

    def not_read():
        raise hqp_here.NotRead("HQPlayer did not answer: what it plays with is read off it")

    monkeypatch.setattr(hqp_here, "start_settings", not_read)
    response = _signed(client, "/api/host/hqplayer-start-settings", {}, TOKEN.encode())
    assert response.status_code == 409 and response.json()["detail"].startswith("HQPlayer did not answer")
    monkeypatch.setattr(hqp_here, "start_settings", lambda: {"start-mode": "1", "start-bitrate": "768000"})
    response = _signed(client, "/api/host/hqplayer-start-settings", {}, TOKEN.encode())
    assert response.status_code == 409 and "start-bitrate does not take" in response.json()["detail"]
    assert list(requests.iterdir()) == []


def test_what_the_host_sees_of_hqplayer_is_kept_by_its_fields_and_form(node, monkeypatch):
    client, _, _, _ = node
    import hqp_here
    monkeypatch.setattr(hqp_here, "here", lambda: None)        # no HQPlayer of this machine's is driven
    for verb, report in (("hqplayer", _hqp_report(log="off", at=1.0)), ("hqplayer-stop", None),
                         ("hqplayer-restart", _hqp_report(log="on", at=2.0))):
        assert _signed(client, host_channel.ANSWER_PATH, {"verb": verb, "outcome": "done", "detail": "x",
                                                          "report": report}, KEY.encode()).status_code == 200
    state = client.get("/api/host/hqplayer", headers=_get_headers("/api/host/hqplayer")).json()
    assert state["agent"] is True and state["controllable"] is True and state["here"] is False
    host = state["host"]
    assert host["settings"]["log"] == "on" and host["settings"]["network"] is None
    assert "volume-limit" not in host["settings"]
    assert host["cards"] == [{"id": "Standa", "name": "USB-Audio - Cyan 2"}]
    assert state["answer"] is None                  # asked only with ?look=1, and only of an HQPlayer here


def test_an_answer_that_hqplayer_answers_closes_the_nodes_breaker(node, monkeypatch):
    client, _, _, _ = node
    import hqp_here
    closed = []
    monkeypatch.setattr(hqp_here, "answered_on_the_host", lambda: closed.append(1))
    report = json.loads(_hqp_report())
    report["at"] = 1.0
    for answering, outcome in ((False, "done"), (True, "done")):
        report["answering"] = answering
        assert _signed(client, host_channel.ANSWER_PATH, {"verb": "hqplayer-start", "outcome": outcome, "detail": "x",
                                                          "report": json.dumps(report)}, KEY.encode()).status_code == 200
    assert closed == [1]


def test_hqplayers_dsp_is_put_back_though_the_pages_could_not_be_told(node, monkeypatch):
    """The agent's own second word of a restart is a replay, which puts
    nothing back: what comes after the put-back may not keep it from going."""
    client, _, _, _ = node
    import hqp_here
    from routers import host
    put, execute = threading.Event(), host.db_execute

    def no_notice(sql, *given):
        if sql == "NOTIFY sautium_notices":
            raise psycopg2.OperationalError("connection pool exhausted")
        return execute(sql, *given)
    monkeypatch.setattr(host, "db_execute", no_notice)
    monkeypatch.setattr(hqp_here, "after_restart", lambda outcome, view: put.set())
    with pytest.raises(psycopg2.OperationalError):
        _signed(client, host_channel.ANSWER_PATH, {"verb": "hqplayer-restart", "outcome": "done", "detail": "x",
                                                   "report": _hqp_report()}, KEY.encode())
    assert put.wait(10)


def test_who_waits_for_an_answer_is_woken_on_his_loop(node):
    from routers import host

    async def asked():
        answered = host_channel.expect("check")
        await asyncio.to_thread(host._answer_taken, host.Answer(verb="check", outcome="current"),
                                asyncio.get_running_loop())
        return await asyncio.wait_for(answered, 10)
    assert asyncio.run(asked()) == "current"


def test_an_answer_that_comes_before_its_question_is_on_record_is_its_answer(node, monkeypatch):
    client, _, conn, _ = node
    from routers import host
    left = host_channel.ask

    def answered_at_once(verb):
        left(verb)
        no_one_waits = SimpleNamespace(call_soon_threadsafe=lambda *given: None)
        host._answer_taken(host.Answer(verb=verb, outcome="current"), no_one_waits)
    monkeypatch.setattr(host_channel, "ask", answered_at_once)
    assert _signed(client, "/api/host/check", {}, TOKEN.encode()).status_code == 200
    with conn.cursor() as cur:
        cur.execute("SELECT outcome::text, answered_at >= asked_at FROM host_requests")
        assert cur.fetchall() == [("current", True)]


# -- the checkout the agent said (SAUTIUM-WHERE-1, B-303) ---------------------------------------

def test_the_agents_checkout_is_kept_and_a_new_one_told_to_the_pages(node, monkeypatch):
    """Every answer says the checkout the agent runs from: the newest one
    said is the folder the pages say a console command in, and an answer
    that says another tells them (the Library's `console`, the agent's
    node with that folder) — the same one again tells nobody."""
    client, _, conn, _ = node
    from routers import host as host_router, settings as settings_router
    told = []
    monkeypatch.setattr(settings_router, "tell_console", lambda place: told.append(place.folder)
                        if place.kind == "agent" else pytest.fail(f"told {place}"))
    assert host_router.host_folder() is None

    def answer(verb, root):
        body = {"verb": verb, "outcome": "current" if verb == "check" else "done", "detail": "x"}
        if root is not None:
            body["root"] = root
        return _signed(client, host_channel.ANSWER_PATH, body, KEY.encode())

    assert answer("check", "/home/<user>/sautium").status_code == 200
    assert host_router.host_folder() == "/home/<user>/sautium" and told == ["/home/<user>/sautium"]
    assert answer("diagnostics", "/home/<user>/sautium").status_code == 200
    assert told == ["/home/<user>/sautium"]
    # an agent of a release before this one says none: the folder said stands
    assert answer("hqplayer", None).status_code == 200
    assert host_router.host_folder() == "/home/<user>/sautium" and told == ["/home/<user>/sautium"]
    # the checkout moved: its newest answer is the folder
    assert answer("check", "/srv/music box/sautium").status_code == 200
    assert host_router.host_folder() == "/srv/music box/sautium"
    assert told == ["/home/<user>/sautium", "/srv/music box/sautium"]
    with conn.cursor() as cur:
        cur.execute("SELECT verb::text, root FROM host_requests ORDER BY verb")
        assert cur.fetchall() == [("check", "/srv/music box/sautium"), ("diagnostics", "/home/<user>/sautium"),
                                  ("hqplayer", None)]
    # no agent on this node (its channel's key gone): nothing is said of a folder
    monkeypatch.setattr(host_channel, "_KEY", None)
    assert host_router.host_folder() is None


def test_what_the_node_is_is_read_of_what_it_knows_of_itself(node, monkeypatch, tmp_path):
    """B-318: the console's steps are said by what the node is, decided in
    one place (routers/host.console_place) from facts the node holds — its
    container, the agent's channel and folder, the host's network (the
    Linux file's alone), a packaged copy's build stamp — never per call
    site."""
    import claude_code_runner
    from config import settings
    from desktop import updater
    from routers import host as host_router
    client, _, _, _ = node
    monkeypatch.setattr(claude_code_runner, "IN_DOCKER", True)
    monkeypatch.setattr(settings, "sautium_host_network", True)
    assert host_router.console_place() == ("agent", None)          # the agent before its first answer
    assert _signed(client, host_channel.ANSWER_PATH, {"verb": "check", "outcome": "current", "detail": "x",
                                                      "root": "/home/<user>/sautium"},
                   KEY.encode()).status_code == 200
    assert host_router.console_place() == ("agent", "/home/<user>/sautium")
    monkeypatch.setattr(host_channel, "_KEY", None)                # no agent: its folder is never said
    assert host_router.console_place() == ("linux", None)
    monkeypatch.setattr(settings, "sautium_host_network", False)
    assert host_router.console_place() == ("by_hand", None)
    monkeypatch.setattr(claude_code_runner, "IN_DOCKER", False)
    monkeypatch.setattr(updater, "get_project_root", lambda: tmp_path)
    assert host_router.console_place() == ("launcher", None)
    (tmp_path / ".sautium_build").write_text("0.3.7-win-x64\n")
    assert host_router.console_place() == ("launcher_copy", None)


@pytest.mark.parametrize("root", ["sautium", "~/sautium", "/home/u/sau\ntium", "/home/u/\x1b[31m", "/home/u/\x85x",
                                  "/home/u/\u2028x", "/" + "a" * 4096])
def test_a_checkout_not_an_absolute_line_is_refused(node, root):
    client, _, conn, _ = node
    response = _signed(client, host_channel.ANSWER_PATH,
                       {"verb": "check", "outcome": "current", "detail": "x", "root": root}, KEY.encode())
    assert response.status_code == 422
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM host_requests")
        assert cur.fetchone() == (0,)


def test_a_pages_connection_is_told_the_folder_at_its_start(node, monkeypatch):
    """The folder rides the page's one stream with what the node is
    (`console`): said at connect (a database read), and after it when an
    answer says another."""
    import asyncio
    client, _, _, _ = node
    from routers import settings as settings_router
    monkeypatch.setattr(settings_router._guidance, "said", {"tasks": []})     # the trail is not this test's
    monkeypatch.setattr(settings_router, "_console_said", None)
    import claude_code_runner
    monkeypatch.setattr(claude_code_runner, "IN_DOCKER", True)
    loop = asyncio.new_event_loop()
    stream = settings_router.open_library_stream(loop)
    try:
        words = dict(loop.run_until_complete(settings_router.library_connect_words(stream)))
        assert words["console"] == {"kind": "agent", "folder": None}
        settings_router.library_owed_words(stream)
        assert _signed(client, host_channel.ANSWER_PATH, {"verb": "check", "outcome": "current", "detail": "x",
                                                          "root": "/home/<user>/sautium"},
                       KEY.encode()).status_code == 200
        loop.run_until_complete(asyncio.sleep(0))
        said = {"kind": "agent", "folder": "/home/<user>/sautium"}
        assert ("console", said) in settings_router.library_owed_words(stream)
        words = dict(loop.run_until_complete(settings_router.library_connect_words(stream)))
        assert words["console"] == said
    finally:
        settings_router.close_library_stream(stream)
        loop.close()


def test_the_supplys_read_is_kept_and_the_share_runs_by_the_newest(node, monkeypatch):
    """MORE-BUILD-1: the node asks the agent to read the power supply once a
    start; the answer's report is kept for the next start, and this
    process's supply state — what the share runs by and This machine says —
    takes this start's read over the kept one, said as such."""
    import hardware_profile
    client, requests, conn, woken = node
    from routers import host as host_router
    kept = json.dumps({"v": 1, "model": "Raspberry Pi 5 Model B Rev 1.0", "max_current_ma": 3000,
                       "usb_high": False})
    with conn.cursor() as cur:
        cur.execute("INSERT INTO host_requests (verb, asked_at, outcome, report, answered_at) "
                    "VALUES ('power', now() - interval '2 days', 'done', %s, now() - interval '2 days')", (kept,))
    hardware_profile.supply_from_kept()
    read = hardware_profile.supply_read()
    assert (read["max_current_ma"], read["kept"]) == (3000, True) and hardware_profile.supply_weak()
    assert host_router.ask_power() is True
    assert [p.name for p in requests.iterdir()] == ["power"]
    assert hardware_profile.supply_read()["kept"]               # asked, not answered yet: the kept read stands
    report = json.dumps({"v": 1, "model": "Raspberry Pi 5 Model B Rev 1.0", "max_current_ma": 5000,
                         "usb_high": True})
    assert _signed(client, host_channel.ANSWER_PATH, {"verb": "power", "outcome": "done", "detail": "read",
                                                      "report": report}, KEY.encode()).status_code == 200
    read = hardware_profile.supply_read()
    assert (read["max_current_ma"], read["usb_high"], read["kept"]) == (5000, True, False)
    assert not hardware_profile.supply_weak()
    with conn.cursor() as cur:
        cur.execute("SELECT report FROM host_requests WHERE verb = 'power'")
        assert json.loads(cur.fetchone()[0])["max_current_ma"] == 5000    # the next start's kept read
    assert "host" in woken
    assert _signed(client, host_channel.ANSWER_PATH, {"verb": "power", "outcome": "floor", "detail": ""},
                   KEY.encode()).status_code == 422
    monkeypatch.setattr(host_channel, "_KEY", None)
    assert host_router.ask_power() is False                   # no agent: nothing asked


# -- the machine restarted or turned off (PI-POWER-1, B-361) ----------------------

def _power_read(conn, machine=None, at="now()"):
    report = json.dumps({"v": 1, "model": None, "max_current_ma": None, "usb_high": None,
                         **({"machine": machine} if machine is not None else {})})
    with conn.cursor() as cur:
        cur.execute("INSERT INTO host_requests (verb, asked_at, outcome, report, answered_at) "
                    f"VALUES ('power', {at}, 'done', %s, {at}) ON CONFLICT (verb) DO UPDATE SET "
                    "report = EXCLUDED.report, answered_at = EXCLUDED.answered_at", (report,))


ALLOWED = {"poweroff": "yes", "reboot": "yes", "linger": True, "held": []}


@pytest.mark.parametrize("machine, acts, stop, missing", [
    (None, False, False, None),                                   # no read of the machine yet: nothing offered
    (ALLOWED, True, True, None),
    ({**ALLOWED, "linger": False}, False, False, "linger"),
    # Stop Sautium needs no right of logind's: lingering alone
    ({**ALLOWED, "poweroff": "challenge", "reboot": "challenge"}, False, True, "right"),
    ({**ALLOWED, "poweroff": "challenge", "reboot": "challenge",
      "held": [{"who": "apt", "why": "upgrading"}]}, False, True, "held"),
    ({**ALLOWED, "poweroff": "challenge", "reboot": "challenge", "linger": False}, False, False, "linger"),
])
def test_the_machines_acts_are_offered_by_the_agents_last_read(node, machine, acts, stop, missing):
    client, _, conn, _ = node
    _power_read(conn, machine)
    said = client.get("/api/host", headers=_get_headers("/api/host")).json()["machine"]
    assert said["acts"] == {"stop": stop, "reboot": acts, "poweroff": acts}
    assert (said["read"], said["missing"], said["going"], said["said"]) == (machine is not None, missing, None, None)


def test_the_floors_time_left_is_the_kernels_count_at_the_answers_moment(node, monkeypatch, tmp_path):
    """The seconds until Restart and Turn off may go, by the uptime the agent
    reads too: the page counts them down by its own clock."""
    client, _, conn, _ = node
    _power_read(conn, ALLOWED)
    uptime = tmp_path / "uptime"
    monkeypatch.setattr(host_channel, "UPTIME", uptime)
    for up, left in (("137.42 900.1\n", 463), ("599.5 1.0\n", 1), ("600.0 1.0\n", 0), ("86400.0 1.0\n", 0)):
        uptime.write_text(up)
        said = client.get("/api/host", headers=_get_headers("/api/host")).json()["machine"]
        assert said["floor_left"] == left, up
        assert said["acts"]["reboot"] is True                  # the floor is the agent's; the page only counts it


@pytest.fixture
def parking(node, scratch_dsn, monkeypatch):
    """The node's act with its playback's stop watched — what is on disk when
    it runs — and the backups' making lock taken on the test's database."""
    from config import settings
    from playback.manager import manager
    from routers import host as host_router, settings as settings_router
    client, requests, conn, woken = node
    monkeypatch.setattr(settings, "postgres_db", scratch_dsn.rsplit("/", 1)[-1])
    order = []
    monkeypatch.setattr(manager, "stop_for_the_machine",
                        lambda within: order.append(("stop", within, sorted(p.name for p in requests.iterdir()))))
    real = settings_router.report_change

    def report(key, address, act="", **facts):
        order.append(("report", key, facts, sorted(p.name for p in requests.iterdir())))
        real(key, address, act=act, **facts)
    monkeypatch.setattr(settings_router, "report_change", report)
    _power_read(conn, ALLOWED)
    yield client, requests, conn, order
    host_router._let_the_making_go()


def _going(machine):
    """The act under way, its stage — and its time so far, seconds counted
    by the database at the answer's moment (the page counts on from them)."""
    going = machine["going"]
    assert set(going) == {"act", "stage", "since_s"} and 0 <= going["since_s"] < 60, going
    return going["act"], going["stage"]


def _a_backup_starts(dsn) -> bool:
    """Whether a backup maker in another session would get the making's lock."""
    import backup
    maker = psycopg2.connect(dsn)
    try:
        with maker.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)", (backup.MAKING_LOCK_KEY,))
            return cur.fetchone()[0]
    finally:
        maker.close()


def test_the_act_is_asked_and_said_and_what_sounds_stops_at_the_agents_done(parking, scratch_dsn):
    """Nothing stops at the press: the agent may still refuse. From the
    press no backup starts to be cut; the music stops when the agent's
    `done` comes, before the answer is taken (the agent stops the backend
    next)."""
    client, requests, conn, order = parking
    response = _signed(client, "/api/host/poweroff?act=page-1", {}, TOKEN.encode())
    assert response.status_code == 200, response.text
    assert order == [("report", "change.machine", {"change": "poweroff"}, ["poweroff"])]
    with conn.cursor() as cur:
        cur.execute("SELECT value->>'change', value->>'act' FROM user_settings WHERE key = 'change.machine'")
        assert cur.fetchone() == ("poweroff", hashlib.sha256(b"page-1").hexdigest())
    assert not _a_backup_starts(scratch_dsn)
    machine = client.get("/api/host", headers=_get_headers("/api/host")).json()["machine"]
    assert _going(machine) == ("poweroff", "asked")
    # the act's own hold of the making is no backup being made
    assert machine["busy"] is None
    # asked again (another page) while it goes: refused
    again = _signed(client, "/api/host/reboot", {}, TOKEN.encode())
    assert (again.status_code, again.json()["detail"]) == (409, "This machine is already turning off.")
    assert len(order) == 1 and [p.name for p in requests.iterdir()] == ["poweroff"]
    assert _signed(client, host_channel.ANSWER_PATH, {"verb": "poweroff", "outcome": "done",
                                                      "detail": "Sautium stops, then this machine turns off"},
                   KEY.encode()).status_code == 200
    assert order[1] == ("stop", 8.0, ["poweroff"])
    machine = client.get("/api/host", headers=_get_headers("/api/host")).json()["machine"]
    assert _going(machine) == ("poweroff", "stopping") and machine["busy"] is None
    assert not _a_backup_starts(scratch_dsn)                 # held until the process ends with the node's stop


@pytest.mark.parametrize("verb", ["stop", "reboot", "poweroff"])
def test_a_machines_act_whose_token_ended_past_the_door_leaves_nothing(parking, scratch_dsn, tmp_path,
                                                                        monkeypatch, verb):
    """A stop or a turn-off holds the node down until someone at the machine
    starts it, and a restart is the same act: each is left only under the
    token of now (routers/auth.act_as_signer). A token that ends once the
    signing middleware has let the request through — a sign-out on the
    app's own way to the act — leaves no request, holds no backup and says
    nothing; the refusal is the door's own to a dead token."""
    from routers import host as host_router
    client, requests, conn, order = parking

    class EndsPastTheDoor:
        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            monkeypatch.setattr(device_auth, "_grant", lambda: (GRANT[0] + 1, GRANT[1]))
            await self.app(scope, receive, send)
    app = FastAPI()
    app.include_router(host_router.router)
    app.add_middleware(EndsPastTheDoor)
    door = auth_hmac.HMACAuthMiddleware(app, tmp_path / ".api_secret")
    monkeypatch.setattr(door, "_get_secret", lambda: SECRET)
    response = _signed(TestClient(door, base_url="http://127.0.0.1:8800"), f"/api/host/{verb}?act=page-1", {},
                       TOKEN.encode())
    assert (response.status_code, response.headers["x-sautium-auth-error"]) == (401, "bad-sig")
    assert order == [] and list(requests.iterdir()) == [] and _a_backup_starts(scratch_dsn)
    with conn.cursor() as cur:
        cur.execute("SELECT verb FROM host_requests")
        assert cur.fetchall() == [("power",)]                 # the agent's read of the machine alone


def test_the_agents_refusal_lets_the_backups_go_and_stops_nothing(parking, scratch_dsn):
    client, requests, conn, order = parking
    assert _signed(client, "/api/host/reboot", {}, TOKEN.encode()).status_code == 200
    assert _signed(client, host_channel.ANSWER_PATH, {"verb": "reboot", "outcome": "floor",
                                                      "detail": "this machine started 3 min ago"},
                   KEY.encode()).status_code == 200
    assert [entry[0] for entry in order] == ["report"]
    assert _a_backup_starts(scratch_dsn)
    # and the act may be asked again
    assert _signed(client, "/api/host/reboot", {}, TOKEN.encode()).status_code == 200


def test_a_backup_being_made_or_an_update_refuses_the_act_before_anything_is_touched(parking, scratch_dsn):
    client, requests, conn, order = parking
    import backup
    maker = psycopg2.connect(scratch_dsn)
    try:
        maker.cursor().execute("SELECT pg_advisory_lock(%s)", (backup.MAKING_LOCK_KEY,))
        response = _signed(client, "/api/host/reboot", {}, TOKEN.encode())
        assert response.status_code == 409
        assert response.json()["detail"].startswith("A backup is being made.")
    finally:
        maker.close()
    with conn.cursor() as cur:
        cur.execute("INSERT INTO host_requests (verb, asked_at) VALUES ('update', now())")
    response = _signed(client, "/api/host/poweroff", {}, TOKEN.encode())
    assert (response.status_code, response.json()["detail"]) == (
        409, "Sautium is updating. Wait until it is back, then turn off this machine.")
    assert order == [] and list(requests.iterdir()) == [] and _a_backup_starts(scratch_dsn)
    # an update asked before this run that the agent never answered is the agent's to refuse
    with conn.cursor() as cur:
        from routers import host as host_router
        cur.execute("UPDATE host_requests SET asked_at = %s - interval '1 min' WHERE verb = 'update'",
                    (host_router._STARTED,))
    assert _signed(client, "/api/host/poweroff", {}, TOKEN.encode()).status_code == 200


def test_an_act_the_machine_would_not_let_is_refused_and_the_bare_name_never_parks(parking, monkeypatch):
    client, requests, conn, order = parking
    _power_read(conn, {**ALLOWED, "linger": False})
    response = _signed(client, "/api/host/reboot", {}, TOKEN.encode())
    assert response.status_code == 409 and "./sautium power" in response.json()["detail"]
    assert order == [] and list(requests.iterdir()) == []
    monkeypatch.setattr(host_channel, "_KEY", None)
    assert _signed(client, "/api/host/reboot", {}, TOKEN.encode()).status_code == 409
    # the generic request route never leaves the act's request: only its own route, which parks first
    from fastapi import HTTPException
    from routers import host as host_router
    with pytest.raises(HTTPException) as refused:
        host_router.ask("poweroff")
    assert refused.value.status_code == 404 and list(requests.iterdir()) == []


def test_what_the_agent_said_is_this_runs_and_an_earlier_runs_act_is_history(parking, monkeypatch):
    client, requests, conn, order = parking
    from routers import host as host_router
    assert _signed(client, "/api/host/reboot", {}, TOKEN.encode()).status_code == 200
    assert _signed(client, host_channel.ANSWER_PATH, {"verb": "reboot", "outcome": "floor",
                                                      "detail": "restarted 3 min ago"}, KEY.encode()).status_code == 200
    machine = client.get("/api/host", headers=_get_headers("/api/host")).json()["machine"]
    assert (machine["going"], machine["said"]) == (None, {"act": "reboot", "outcome": "floor",
                                                         "detail": "restarted 3 min ago"})
    # a `done` of the run before the machine's restart: the act is over, nothing goes
    assert _signed(client, host_channel.ANSWER_PATH, {"verb": "reboot", "outcome": "done", "detail": "x"},
                   KEY.encode()).status_code == 200
    from datetime import datetime, timedelta, timezone
    monkeypatch.setattr(host_router, "_STARTED", datetime.now(timezone.utc) + timedelta(seconds=5))
    machine = client.get("/api/host", headers=_get_headers("/api/host")).json()["machine"]
    assert (machine["going"], machine["said"], machine["acts"]["reboot"]) == (None, None, True)


def test_stop_sautium_parks_as_the_machines_acts_do_with_no_right_of_loginds(parking, scratch_dsn):
    """Its own route, said as a report as the others; where logind's right is
    missing it still goes; the music stops at the agent's `done`."""
    client, requests, conn, order = parking
    _power_read(conn, {**ALLOWED, "poweroff": "challenge", "reboot": "challenge"})
    response = _signed(client, "/api/host/stop?act=page-1", {}, TOKEN.encode())
    assert response.status_code == 200, response.text
    assert order == [("report", "change.machine", {"change": "stop"}, ["stop"])]
    assert not _a_backup_starts(scratch_dsn)
    again = _signed(client, "/api/host/stop", {}, TOKEN.encode())
    assert (again.status_code, again.json()["detail"]) == (409, "Sautium is already stopping.")
    assert _signed(client, host_channel.ANSWER_PATH, {"verb": "stop", "outcome": "done",
                                                      "detail": "Sautium stops; this machine stays on"},
                   KEY.encode()).status_code == 200
    assert order[1] == ("stop", 8.0, ["stop"])
    machine = client.get("/api/host", headers=_get_headers("/api/host")).json()["machine"]
    assert _going(machine) == ("stop", "stopping")


def test_stop_sautium_is_refused_by_a_backup_an_update_or_a_node_that_would_not_start_with_the_machine(
        parking, scratch_dsn):
    client, requests, conn, order = parking
    import backup
    maker = psycopg2.connect(scratch_dsn)
    try:
        maker.cursor().execute("SELECT pg_advisory_lock(%s)", (backup.MAKING_LOCK_KEY,))
        response = _signed(client, "/api/host/stop", {}, TOKEN.encode())
        assert (response.status_code, response.json()["detail"]) == (
            409, "A backup is being made. Wait until it has finished, or cancel it, then stop Sautium.")
    finally:
        maker.close()
    _power_read(conn, {**ALLOWED, "linger": False})
    response = _signed(client, "/api/host/stop", {}, TOKEN.encode())
    assert (response.status_code, response.json()["detail"]) == (
        409, "Sautium would not start again after this machine starts: on it, run ./sautium power in the folder "
             "Sautium was installed in.")
    _power_read(conn, ALLOWED)
    with conn.cursor() as cur:
        cur.execute("INSERT INTO host_requests (verb, asked_at) VALUES ('update', now())")
    response = _signed(client, "/api/host/stop", {}, TOKEN.encode())
    assert (response.status_code, response.json()["detail"]) == (
        409, "Sautium is updating. Wait until it is back, then stop Sautium.")
    assert order == [] and list(requests.iterdir()) == []
    # its failure past the stop lets the backups go, said as this run's
    with conn.cursor() as cur:
        cur.execute("DELETE FROM host_requests WHERE verb = 'update'")
    assert _signed(client, "/api/host/stop", {}, TOKEN.encode()).status_code == 200
    assert _signed(client, host_channel.ANSWER_PATH, {"verb": "stop", "outcome": "failed",
                                                      "detail": "the database did not stop cleanly (exit 137). "
                                                                "Sautium was started again."},
                   KEY.encode()).status_code == 200
    assert _a_backup_starts(scratch_dsn)
    machine = client.get("/api/host", headers=_get_headers("/api/host")).json()["machine"]
    assert machine["said"]["act"] == "stop" and machine["going"] is None


def test_what_holds_the_three_back_is_said_with_its_time_so_far(parking, scratch_dsn, monkeypatch):
    """`busy`: an update asked in this run and not yet answered, else a
    backup being made by any maker — never the act's own hold of the making
    — with the seconds it has run: what the page captions under the buttons
    it disables (the owner's word, 2026-12-12)."""
    client, requests, conn, order = parking
    import backup
    from datetime import datetime, timedelta, timezone
    from routers import host as host_router
    monkeypatch.setattr(host_router, "_STARTED", datetime.now(timezone.utc) - timedelta(minutes=10))
    read = lambda: client.get("/api/host", headers=_get_headers("/api/host")).json()["machine"]  # noqa: E731
    assert read()["busy"] is None

    def since() -> int:
        with conn.cursor() as cur:
            cur.execute("SELECT floor(extract(epoch FROM now() - asked_at))::int FROM host_requests WHERE verb = 'update'")
            return cur.fetchone()[0]
    maker = psycopg2.connect(scratch_dsn)
    try:
        with maker.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock(%s)", (backup.MAKING_LOCK_KEY,))
        busy = read()["busy"]
        assert busy["why"] == "backup" and 0 <= busy["since_s"] < 60
        with conn.cursor() as cur:
            cur.execute("INSERT INTO host_requests (verb, asked_at) VALUES ('update', now() - interval '75 s')")
        asked, busy, by = since(), read()["busy"], since()
        assert set(busy) == {"why", "since_s"} and busy["why"] == "update"        # the update wins: it stops the node
        assert 75 <= asked <= busy["since_s"] <= by
        with conn.cursor() as cur:
            cur.execute("UPDATE host_requests SET answered_at = now(), outcome = 'done' WHERE verb = 'update'")
        assert read()["busy"]["why"] == "backup"
    finally:
        maker.close()
    assert read()["busy"] is None
    # an update the console ran (`./sautium update`): its answer with no ask here holds nothing back
    with conn.cursor() as cur:
        cur.execute("UPDATE host_requests SET asked_at = NULL, answered_at = now(), outcome = 'done' "
                    "WHERE verb = 'update'")
    assert read()["busy"] is None
    # an update asked before this run is the agent's: it holds nothing back here
    with conn.cursor() as cur:
        cur.execute("UPDATE host_requests SET answered_at = NULL, asked_at = %s - interval '1 min' "
                    "WHERE verb = 'update'", (host_router._STARTED,))
    assert read()["busy"] is None


def test_a_backups_maker_says_its_taking_and_letting_go_and_the_pages_are_told(node, scratch_dsn, monkeypatch):
    """backup.MAKING_CHANNEL, by every maker (PlaybackHold): its making's
    lock let go before its end is said, so a page that reads at the word
    finds it free; the node's listener tells the pages `backup`."""
    import backup
    from routers import settings as settings_router
    client, _, conn, woken = node
    listen = psycopg2.connect(scratch_dsn)
    listen.autocommit = True
    listen.cursor().execute(f"LISTEN {backup.MAKING_CHANNEL}")
    hold = backup.PlaybackHold(scratch_dsn)
    assert hold.sole_maker() is False

    def heard():
        # the notify reaches the listener's socket on its own time: waited for, bounded
        assert select.select([listen], [], [], 5)[0], "nothing said"
        listen.poll()
        said = [n.payload for n in listen.notifies]
        listen.notifies.clear()
        return said
    hold.say_making()
    assert heard() == ["made"]
    hold.close()
    assert heard() == ["ended"]
    assert _a_backup_starts(scratch_dsn)
    listen.close()

    class Notify:
        channel = backup.MAKING_CHANNEL
        payload = "ended"
    woken.clear()
    settings_router._on_sync_notify([Notify()])
    assert woken == ["backup"]
    assert backup.MAKING_CHANNEL in settings_router._sync_listener.channels


# -- an update's stages and its expected length (UPDATE-STAGES-1, B-412) -------------------------

def _stage(client, stage, size=None, **extra):
    return _signed(client, host_channel.ANSWER_PATH, {"verb": "update", "stage": stage, "size": size, **extra},
                   KEY.encode())


def _update_row(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT stage::text, stage_at IS NOT NULL, stage_bytes, outcome::text, copied_bytes, "
                    "copy_seconds, restart_seconds FROM host_requests WHERE verb = 'update'")
        return cur.fetchone()


def test_a_stage_is_kept_on_the_updates_row_and_is_no_answer(node):
    from routers import host
    client, _, conn, woken = node
    assert _signed(client, "/api/host/update", {}, TOKEN.encode()).status_code == 200
    assert host.update_running() is None     # asked, no stage told yet: the page's own words (an older agent tells none)
    woken.clear()
    assert _stage(client, "download", 2_700_000_000).status_code == 200
    assert _update_row(conn) == ("download", True, 2_700_000_000, None, None, None, None)
    assert woken == ["host"]                                # This machine reads it; the notices hear it by NOTIFY
    running = host.update_running()
    assert (running["stage"], running["size"]) == ("download", 2_700_000_000) and 0 <= running["stage_s"] <= 1
    assert _stage(client, "stop", 5).status_code == 200      # a size is a download's alone
    assert _update_row(conn)[:3] == ("stop", True, None)
    # never another verb's, never beside an outcome, never a stage the agent does not tell, never another signer
    for body in ({"verb": "check", "stage": "stop"}, {"verb": "update", "stage": "stop", "outcome": "updated"},
                 {"verb": "update", "stage": "copy"}):
        assert _signed(client, host_channel.ANSWER_PATH, body, KEY.encode()).status_code == 422, body
    assert _signed(client, host_channel.ANSWER_PATH, {"verb": "update", "stage": "stop"},
                   TOKEN.encode()).status_code == 401
    # the answer ends it, and keeps what the update measured here until one measures it again
    times = {"copied_bytes": 32_000_000_000, "copy_seconds": 185.6, "restart_seconds": 81.5}
    assert _signed(client, host_channel.ANSWER_PATH, {"verb": "update", "outcome": "updated", "detail": "moved",
                                                      "release": "v0.3.1", "times": times},
                   KEY.encode()).status_code == 200
    assert host.update_running() is None
    assert _update_row(conn)[3:] == ("updated", 32_000_000_000, 185.6, 81.5)
    assert _signed(client, host_channel.ANSWER_PATH, {"verb": "update", "outcome": "floor", "detail": "a day"},
                   KEY.encode()).status_code == 200
    assert _update_row(conn)[4:] == (32_000_000_000, 185.6, 81.5)
    # a new ask clears the stages the one before told; asked again while it waits (another page), it is the
    # same update: its stage stays
    assert _signed(client, "/api/host/update", {}, TOKEN.encode()).status_code == 200
    assert _update_row(conn)[:3] == (None, False, None)
    assert _stage(client, "verify").status_code == 200
    assert _signed(client, "/api/host/update", {}, TOKEN.encode()).status_code == 200
    assert _update_row(conn)[:3] == ("verify", True, None) and host.update_running()["stage"] == "verify"


def test_an_update_asked_before_this_run_is_under_way_only_past_its_stop(node, monkeypatch):
    """The run the update's own start began says `finishing` until the
    agent's answer; an ask of an earlier run with no stop told (the node
    restarted on its own) is none this node knows to be under way."""
    from datetime import datetime, timedelta, timezone
    from routers import host
    client, _, conn, _ = node
    assert _signed(client, "/api/host/update", {}, TOKEN.encode()).status_code == 200
    assert _stage(client, "download", 1 << 30).status_code == 200
    later = datetime.now(timezone.utc) + timedelta(seconds=5)
    monkeypatch.setattr(host, "_STARTED", later)
    assert host.update_running() is None
    monkeypatch.setattr(host, "_STARTED", datetime.now(timezone.utc) - timedelta(hours=1))
    assert _stage(client, "stop").status_code == 200
    monkeypatch.setattr(host, "_STARTED", later)
    assert host.update_running()["stage"] == "finishing"
    assert _signed(client, host_channel.ANSWER_PATH, {"verb": "update", "outcome": "undone", "detail": "back"},
                   KEY.encode()).status_code == 200
    assert host.update_running() is None


def test_the_expected_length_is_this_databases_size_at_the_rate_measured_here(node, monkeypatch):
    from routers import host
    import math
    client, _, conn, _ = node
    plan = host.update_plan()
    size = plan["database_bytes"]
    assert size > 0 and plan == {"database_bytes": size, "copy_s": math.ceil(size / host.COPY_BYTES_PER_S),
                                 "restart_s": host.RESTART_S, "measured": False}
    # the last copy here copied three times this size in 10 s: this one, about 3.3 s
    times = {"copied_bytes": 3 * size, "copy_seconds": 10.0, "restart_seconds": 70.2}
    assert _signed(client, host_channel.ANSWER_PATH, {"verb": "update", "outcome": "updated", "detail": "moved",
                                                      "times": times}, KEY.encode()).status_code == 200
    plan = host.update_plan()
    assert (plan["copy_s"], plan["restart_s"], plan["measured"]) == (4, 71, True)
    # said with an offer alone: the question before the update says it
    state = client.get("/api/host", headers=_get_headers("/api/host")).json()
    assert state["offered"] is None and state["update_plan"] is None
    from desktop import updater
    monkeypatch.setattr(updater, "installer_version", lambda: (0, 3, 0))
    assert _signed(client, host_channel.ANSWER_PATH, {"verb": "check", "outcome": "offered", "detail": "",
                                                      "release": "v0.3.1"}, KEY.encode()).status_code == 200
    state = client.get("/api/host", headers=_get_headers("/api/host")).json()
    assert state["offered"] == "v0.3.1" and state["update_plan"]["copy_s"] == 4
