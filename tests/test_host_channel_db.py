"""The node's side of the host agent (backend/host_channel.py,
backend/routers/host.py) on a real database: a request is an empty file of
the verb's name and a row's asked_at; the answer is taken only under the
channel's key, behind the node's own door, on its one path; a page reads it
and is woken."""

import hashlib
import json
import secrets
import sys
import time
from pathlib import Path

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
TOKEN = "t" * 64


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
    monkeypatch.setattr(device_auth, "current_token", lambda secret: TOKEN)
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
    assert _signed(client, "/api/host/reboot", {}, TOKEN.encode()).status_code == 404
    assert [p.name for p in requests.iterdir()] == ["update"]


def test_a_node_without_an_agent_says_so_and_writes_nothing(node, monkeypatch):
    client, requests, conn, _ = node
    monkeypatch.setattr(host_channel, "_KEY", None)
    assert _signed(client, "/api/host/check", {}, TOKEN.encode()).status_code == 409
    assert list(requests.iterdir()) == []
    state = client.get("/api/host", headers=_get_headers("/api/host"))
    from routers import host as host_router
    assert state.json() == {"available": False, "run": host_router._RUN, "requests": {}, "offered": None}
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
    for verb, outcome in (("check", "updated"), ("diagnostics", "offered"), ("reboot", "done")):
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
