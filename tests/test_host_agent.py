"""The host agent (scripts/host_agent.py; PI-NODE-1 F2, PI-NODE-2A): a host
process that acts on a container's request, so its rule is tested, not only
stated — the host's side never opens a path a container can write. For every
path it touches that a container writes (the requests folder, and what is in
it), a link and a FIFO are planted there from the container's side, and the
agent is shown never to follow or open one. The answer's way back is a
client of a server that may be hostile. And the starter–body interface, the
starter's own update and its way back through the restore unit's shell.

Docker and systemd are not here: the verbs that drive them are checked on a
Pi in the slice's record; the verifier's judgement is test_updater_releases.py's
(survey_fetched)."""

import hashlib
import hmac
import http.server
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
BODY = REPO / "scripts" / "host_agent.py"


def _load(path=BODY, name="host_agent"):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ha = _load()
if str(REPO / "backend") not in sys.path:
    sys.path.insert(0, str(REPO / "backend"))
KEY = "ab" * 32


@pytest.fixture
def checkout(tmp_path):
    """A checkout as the agent sees one: host/ with the channel key and the
    starter's folder, run/requests the container's."""
    root = tmp_path / "sautium"
    (root / "host" / "bin").mkdir(parents=True)
    (root / "run" / "requests").mkdir(parents=True)
    (root / "host" / "agent.env").write_text(f"SAUTIUM_HOST_CHANNEL_KEY={KEY}\n")
    return root


@pytest.fixture
def outside(tmp_path):
    """What a link from the container's side points at: a file and a folder
    of the person's that must come out untouched."""
    folder = tmp_path / "home"
    (folder / "keep").mkdir(parents=True)
    (folder / "keep" / "authorized_keys").write_text("the person's\n")
    (folder / ".env").write_text("POSTGRES_PASSWORD=x\n")
    return folder


def _tree(path: Path) -> dict:
    return {p.relative_to(path): (p.read_bytes() if p.is_file() else None)
            for p in sorted(path.rglob("*"))}


# -- the requests folder -------------------------------------------------------

def test_the_names_are_read_and_everything_removed(checkout):
    requests = checkout / "run" / "requests"
    for name in ("update", "check", "nonsense", ".hidden"):
        (requests / name).write_text("whatever the node wrote is never read\n")
    asked, left = ha.drain(checkout)
    assert asked == ["check", "update"] and left == 0
    assert list(requests.iterdir()) == []


def test_a_link_in_the_requests_folder_is_unlinked_never_followed(checkout, outside):
    requests = checkout / "run" / "requests"
    before = _tree(outside)
    (requests / "check").symlink_to(outside / ".env")
    (requests / "update").symlink_to(outside / "keep")
    (requests / "x").symlink_to(outside)
    (requests / "dangling").symlink_to(checkout / "nowhere")
    asked, left = ha.drain(checkout)
    assert asked == ["check", "update"] and left == 0
    assert list(requests.iterdir()) == []
    assert _tree(outside) == before


def test_a_fifo_in_the_requests_folder_is_unlinked_never_opened(checkout):
    requests = checkout / "run" / "requests"
    os.mkfifo(requests / "diagnostics")
    os.mkfifo(requests / "other")
    # Opening a FIFO with no writer blocks: a drain that opened one would hang
    done = []
    worker = threading.Thread(target=lambda: done.append(ha.drain(checkout)), daemon=True)
    worker.start()
    worker.join(10)
    assert done == [(["diagnostics"], 0)]
    assert list(requests.iterdir()) == []


def test_a_folder_is_removed_bottom_up_its_links_unlinked(checkout, outside):
    requests = checkout / "run" / "requests"
    before = _tree(outside)
    deep = requests / "update" / "a" / "b"
    deep.mkdir(parents=True)
    (deep / "link").symlink_to(outside / "keep")
    (deep / "file").write_text("x")
    os.mkfifo(deep / "fifo")
    (requests / "update" / "to-home").symlink_to(outside)
    asked, left = ha.drain(checkout)
    assert asked == ["update"] and left == 0
    assert list(requests.iterdir()) == [] and _tree(outside) == before


def test_a_folder_deeper_than_the_bound_stays_and_is_said(checkout, capfd):
    requests = checkout / "run" / "requests"
    deep = requests / "check"
    for i in range(ha.DRAIN_DEPTH + 2):
        deep = deep / str(i)
    deep.mkdir(parents=True)
    (requests / "diagnostics").write_text("")
    asked, left = ha.drain(checkout)
    assert asked == ["check", "diagnostics"] and left == 1
    assert [p.name for p in requests.iterdir()] == ["check"]
    assert "could not be removed" in capfd.readouterr().err


def test_a_run_folder_or_requests_folder_that_is_a_link_is_never_entered(checkout, outside):
    (outside / "keep" / "check").write_text("")
    before = _tree(outside)
    shutil.rmtree(checkout / "run" / "requests")
    (checkout / "run" / "requests").symlink_to(outside / "keep")
    with pytest.raises(OSError):
        ha.drain(checkout)
    shutil.rmtree(checkout / "run")
    (checkout / "run").symlink_to(outside)
    with pytest.raises(OSError):
        ha.drain(checkout)
    assert _tree(outside) == before


def test_a_name_swapped_for_a_link_mid_removal_is_unlinked(checkout, outside, monkeypatch):
    """A folder the node swaps for a link between the agent's look and its
    open: the open refuses the link (O_NOFOLLOW), and the link is unlinked."""
    requests = checkout / "run" / "requests"
    (requests / "update").mkdir()
    real_open = ha._open_dir

    def swapped(name, dir_fd):
        if name == "update" and dir_fd is not None and (requests / "update").is_dir() \
                and not (requests / "update").is_symlink():
            (requests / "update").rmdir()
            (requests / "update").symlink_to(outside / "keep")
        return real_open(name, dir_fd)

    monkeypatch.setattr(ha, "_open_dir", swapped)
    before = _tree(outside)
    assert ha.drain(checkout) == (["update"], 0)
    assert _tree(outside) == before and list(requests.iterdir()) == []


def test_a_drain_removes_at_most_its_budget_and_says_the_rest(checkout, monkeypatch):
    monkeypatch.setattr(ha, "DRAIN_MAX", 5)
    requests = checkout / "run" / "requests"
    for i in range(12):
        (requests / f"x{i}").write_text("")
    asked, left = ha.drain(checkout)
    assert asked == [] and left > 0
    assert len(list((checkout / "run" / "requests").iterdir())) == 7


# -- what the agent writes: only under ./host/ -----------------------------------

def test_the_agents_files_are_written_without_following_a_link(checkout, outside):
    before = _tree(outside)
    state = checkout / "host" / "state.json"
    state.symlink_to(outside / ".env")
    ha.save_state({"check_at": 1}, checkout)
    assert not state.is_symlink() and json.loads(state.read_text()) == {"check_at": 1}
    assert _tree(outside) == before


def test_a_file_the_agent_reads_is_a_regular_file_of_bounded_size(checkout, outside):
    state = checkout / "host" / "state.json"
    state.symlink_to(outside / ".env")
    with pytest.raises(OSError):
        ha.load_state(checkout)
    state.unlink()
    os.mkfifo(state)
    with pytest.raises(OSError):
        ha.load_state(checkout)       # opened non-blocking, refused as no regular file
    state.unlink()
    state.write_bytes(b"{" + b" " * ha.STATE_MAX + b"}")
    with pytest.raises(OSError):
        ha.load_state(checkout)


def test_one_env_key_is_set_and_every_other_line_kept(tmp_path):
    env = tmp_path / ".env"
    env.write_text("# the person's comment\nPOSTGRES_PASSWORD=secret\nSAUTIUM_BACKEND_IMAGE=old\n"
                   "MUSIC_LIBRARY_PATH='/srv/music'\n")
    env.chmod(0o600)
    ha.set_env(env, "SAUTIUM_BACKEND_IMAGE", "sautium-backend:v0.3.0-abc")
    assert env.read_text() == ("# the person's comment\nPOSTGRES_PASSWORD=secret\n"
                               "SAUTIUM_BACKEND_IMAGE=sautium-backend:v0.3.0-abc\n"
                               "MUSIC_LIBRARY_PATH='/srv/music'\n")
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    assert ha.read_env(env)["MUSIC_LIBRARY_PATH"] == "/srv/music"
    ha.set_env(env, "NEW", "1")
    assert env.read_text().endswith("NEW=1\n")


def test_the_node_is_driven_on_the_files_env_names(checkout):
    """A node whose .env names COMPOSE_FILE (an override, the lab's loopback
    one) is driven on those files, as the person's own commands in the
    folder are; else on the Linux file."""
    assert ha.compose_cmd(checkout) == ["docker", "compose", "-f", "docker-compose.pi.yml"]
    (checkout / ".env").write_text("COMPOSE_FILE=docker-compose.pi.yml:lab.yml\n")
    assert ha.compose_cmd(checkout) == ["docker", "compose"]


def test_the_dockerfile_the_update_builds_is_the_linux_files():
    yaml = pytest.importorskip("yaml")
    spec = yaml.safe_load((REPO / ha.COMPOSE_FILE).read_text())["services"]["backend"]
    assert spec["build"]["dockerfile"] == ha.DOCKERFILE
    assert spec["container_name"] == ha.BACKEND
    assert yaml.safe_load((REPO / ha.COMPOSE_FILE).read_text())["services"]["postgres"][
        "container_name"] == ha.POSTGRES
    assert spec["image"] == "${SAUTIUM_BACKEND_IMAGE:-%s}" % ha.DEFAULT_IMAGE


# -- the answer ----------------------------------------------------------------

class _Node(http.server.BaseHTTPRequestHandler):
    seen = []
    status = 200
    redirect_to = None

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        type(self).seen.append((self.path, dict(self.headers), body))
        if type(self).redirect_to:
            self.send_response(307)
            self.send_header("Location", type(self).redirect_to)
        else:
            self.send_response(type(self).status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture
def node():
    handler = type("Node", (_Node,), {"seen": [], "status": 200, "redirect_to": None})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield handler, f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def test_the_answer_is_signed_as_the_nodes_door_checks_it(node):
    handler, api = node
    assert ha.answer("check", "offered", "Sautium 0.3.0 is available", "v0.3.0", None, KEY.encode(), api)
    path, headers, body = handler.seen[0]
    assert path == ha.ANSWER_PATH
    sys.path.insert(0, str(REPO / "backend"))
    import auth_hmac
    assert headers["X-Sautium-Body-Sha256"] == hashlib.sha256(body).hexdigest()
    assert hmac.compare_digest(headers["X-Sautium-Sig"], auth_hmac.sign(
        KEY.encode(), "POST", ha.ANSWER_PATH, headers["X-Sautium-Ts"], body, headers["X-Sautium-Nonce"]))
    assert json.loads(body) == {"verb": "check", "outcome": "offered", "detail": "Sautium 0.3.0 is available",
                                "release": "v0.3.0", "report": None, "replayed": False, "root": str(ha.ROOT)}


def test_the_answer_follows_no_redirect(node):
    handler, api = node
    other = type("Other", (_Node,), {"seen": [], "status": 200, "redirect_to": None})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), other)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        handler.redirect_to = f"http://127.0.0.1:{server.server_address[1]}/elsewhere"
        assert not ha.answer("check", "current", "x", None, None, KEY.encode(), api)
        assert other.seen == []
    finally:
        server.shutdown()


def test_a_node_that_refuses_the_answer_is_said_not_fatal(node, capfd):
    handler, api = node
    handler.status = 500
    assert not ha.answer("update", "failed", "x", None, None, KEY.encode(), api)
    assert "did not take the answer" in capfd.readouterr().err


# The node's door on the answer's path (the channel's key there alone, no other
# signer there): test_host_channel_db.py, behind the real middleware and database.


# -- a run ---------------------------------------------------------------------

def test_a_run_answers_each_asked_verb_once_in_its_order(checkout, node, monkeypatch):
    handler, api = node
    monkeypatch.setenv("SAUTIUM_HOST_STARTER_API", "1")
    for name in ("update", "check", "check2", "diagnostics"):
        (checkout / "run" / "requests" / name).write_text("")
    ran = []

    def verb(name):
        def go(state, now, root, **_):
            ran.append(name)
            return ("done", "made", None, "report") if name == "diagnostics" else ("current", name, None, None)
        return go

    assert ha.run(checkout, api, now=10.0, verbs={v: verb(v) for v in ha.VERBS},
                  start_probe=lambda: None) == 0
    assert ran == ["check", "diagnostics", "update"]
    assert [json.loads(b)["verb"] for _, _, b in handler.seen] == ran
    # B-303: every answer says the checkout the agent runs from, the folder
    # the node's words say a console command in
    assert {json.loads(b)["root"] for _, _, b in handler.seen} == {str(checkout)}


def test_a_verbs_failure_is_an_answer_not_a_failed_start(checkout, node, monkeypatch):
    handler, api = node
    monkeypatch.setenv("SAUTIUM_HOST_STARTER_API", "1")
    (checkout / "run" / "requests" / "check").write_text("")

    def broken(state, now, root):
        raise ha.Refusal("failed", "git fetch failed: no network")

    assert ha.run(checkout, api, now=10.0, verbs={"check": broken}, start_probe=lambda: None) == 0
    assert json.loads(handler.seen[0][2])["outcome"] == "failed"
    assert ha.load_state(checkout)["failed_since_installed"] is True


def test_the_agents_log_keeps_the_checkout_out_and_its_answer_says_it(checkout, node, monkeypatch, capfd):
    """B-303: a refusal says the command in this checkout, to the page; the
    agent's log, which a support bundle carries, names no folder."""
    handler, api = node
    monkeypatch.setenv("SAUTIUM_HOST_STARTER_API", "1")
    (checkout / "run" / "requests" / "check").write_text("")

    def refused(state, now, root):
        raise ha.Refusal("refused", f"x: run {ha.console_command('hqplayer', root)} again")

    assert ha.run(checkout, api, now=10.0, verbs={"check": refused}, start_probe=lambda: None) == 0
    assert json.loads(handler.seen[0][2])["detail"] == f"x: run cd {checkout} && ./sautium hqplayer again"
    logged = capfd.readouterr().err
    assert "check: refused — x: run cd <checkout> && ./sautium hqplayer again" in logged
    assert str(checkout) not in logged


def test_a_run_not_started_by_a_starter_is_refused(checkout, monkeypatch):
    monkeypatch.delenv("SAUTIUM_HOST_STARTER_API", raising=False)
    (checkout / "run" / "requests" / "check").write_text("")
    assert ha.run(checkout, "http://127.0.0.1:9", start_probe=lambda: None) == 2
    assert (checkout / "run" / "requests" / "check").exists()


def test_the_floors(checkout):
    state = {"check_at": 1000.0}
    assert ha.verb_check(state, 1000.0 + ha.CHECK_FLOOR - 1, checkout)[0] == "floor"
    state = {"update_noop_at": 1000.0}
    assert ha.verb_update(state, 1000.0 + ha.UPDATE_NOOP_FLOOR - 1, checkout)[0] == "floor"
    state = {"diagnostics_at": 1000.0}
    assert ha.verb_diagnostics(state, 1000.0 + ha.DIAGNOSTICS_FLOOR - 1, checkout)[0] == "floor"


def test_a_check_answers_what_the_survey_found(monkeypatch):
    commit = "a" * 40
    base = {"head": commit, "installed": {"name": "v0.2.0", "commit": commit}, "offered": None,
            "rewrite": None, "refused": [], "fork": None}
    assert ha._judged(base)[0] == "current"
    assert ha._judged({**base, "offered": {"name": "v0.3.0", "commit": "b" * 40}}) == \
        ("offered", "Sautium 0.3.0 is available", "v0.3.0")
    assert ha._judged({**base, "rewrite": {"name": "v1.0.0", "commit": "c" * 40}})[0] == "rewrite"
    assert ha._judged({**base, "refused": [["v0.3.1", "signed by a key it does not list"]]})[0] == "refused"
    assert ha._judged({**base, "fork": ["v0.3.5", "v0.3.0"]})[0] == "refused"


def test_a_diagnostics_report_carries_no_setup_code():
    # A code of before 2026-11-19 had three groups: scrubbed too, whole
    text = "setup code: K7QM-ZP4X\nan older one: K7QM-ZP4X-9HTR\nnot one: K7QM ZP4X\n"
    scrubbed = ha._scrub(text)
    assert scrubbed == "setup code: [setup code removed]\nan older one: [setup code removed]\nnot one: K7QM ZP4X\n"
    sys.path.insert(0, str(REPO / "backend"))
    import device_auth
    assert ha.SETUP_CODE.pattern == device_auth._SETUP_CODE_FORM.pattern
    # What stands in a code's place is not of a code's form: a scrubbed text reads as one, by the form
    # the node writes and by every form it takes a typed code in (PI-NODE-2C F5)
    assert ha.SETUP_CODE.search(ha.SCRUBBED) is None and device_auth.setup_candidates(ha.SCRUBBED) == []
    assert ha.SETUP_CODE.search(ha._scrub("the code is K7QM-ZP4X (a new one at each start)")) is None


def test_the_scrub_takes_a_setup_code_standing_alone_and_never_an_invite_codes_groups():
    """H8. The scrub was the code's form, unbounded: an invite code — a name,
    `#` and three groups of upper-case hex, of the setup code's alphabet
    whenever they hold no 0 or 1 — lost two of its groups in every kept log
    and every report that named one."""
    for invite in ("listener#ABCD-EF23-4567", "listener#9A8B-7C6D-5E4F", "a#2345-6789-ABCD", "x#2345-6789-0BCD"):
        for line in (f"invite code: {invite}", f"code={invite}", f'"{invite}"', invite, f"({invite}).",
                     f"{invite}\nnext"):
            assert ha._scrub(line) == line, line
    for code in ("K7QM-ZP4X", "K7QM-ZP4X-9HTR"):          # two groups, and three before 2026-11-19
        for before, after in (("", ""), ("code=", ""), ("setup code: ", "\n"), ('"', '"'), ("'", "'"),
                              ("(", ")"), ("is ", "."), ("\t", " (also in setup_code.txt)"), ("a\n", "\nb")):
            assert ha._scrub(f"{before}{code}{after}") == f"{before}{ha.SCRUBBED}{after}", (before, code, after)
    for other in ("AK7QM-ZP4X", "K7QM-ZP4XA", "k7qm-zp4x", "K7QM-ZP4X-9HTR-ABCD"):
        assert ha._scrub(other) == other, other


def test_the_agent_and_the_node_agree_on_the_verbs_and_their_answers():
    sys.path.insert(0, str(REPO / "backend"))
    import host_channel
    assert ha.VERBS == host_channel.VERBS and set(ha.ORDER) == set(ha.VERBS)
    assert ha.ANSWER_PATH == host_channel.ANSWER_PATH
    assert (ha.DETAIL_MAX, ha.REPORT_MAX) == (host_channel.DETAIL_MAX, host_channel.REPORT_MAX)
    outcomes = set().union(*host_channel.OUTCOMES.values())
    sql = (REPO / "desktop" / "migrations" / "001_initial.sql").read_text()
    enum = re.search(r"CREATE TYPE host_outcome AS ENUM \(([^)]*)\)", sql).group(1)
    assert outcomes == set(re.findall(r"'([a-z]+)'", enum))
    sql_verbs = re.search(r"CREATE TYPE host_verb AS ENUM \(([^)]*)\)", sql).group(1)
    assert set(ha.VERBS) == set(re.findall(r"'([a-z-]+)'", sql_verbs))
    stages = re.search(r"CREATE TYPE host_update_stage AS ENUM \(([^)]*)\)", sql).group(1)
    assert ha.STAGES == host_channel.UPDATE_STAGES == tuple(re.findall(r"'([a-z]+)'", stages))
    source = BODY.read_text()

    def returned(name):
        return set(re.findall(r'return \(?"([a-z]+)"', source[source.index(f"def {name}("):].split("\ndef ", 1)[0]))

    assert ha.POWER_VERBS == host_channel.POWER_VERBS and ha.MACHINE_ACTS == host_channel.MACHINE_ACTS
    assert ha.POWER_FLOOR == host_channel.POWER_FLOOR and ha.UPTIME == host_channel.UPTIME   # the page's countdown
    assert ha.ORDER[-3:] == ha.MACHINE_ACTS
    for verb, allowed in host_channel.OUTCOMES.items():
        said = returned(f"verb_{verb.replace('-', '_')}")
        if verb in ("hqplayer-start", "hqplayer-stop", "hqplayer-restart"):
            said |= returned("_hqp_act")        # the three acts' one body
        if verb in ha.POWER_VERBS:
            said |= returned("_power_ready")
        if verb in ha.MACHINE_ACTS:
            said |= returned("park_and_go")
        assert said <= allowed | {"current", "refused"}, verb


@pytest.mark.parametrize("files, said", [
    ({"max_current": (3000).to_bytes(4, "big"), "usb_max_current_enable": (0).to_bytes(4, "big")}, (3000, False)),
    ({"max_current": (5000).to_bytes(4, "big"), "usb_max_current_enable": (1).to_bytes(4, "big")}, (5000, True)),
    ({"max_current": (1500).to_bytes(4, "big")}, (1500, None)),                    # no USB cell
    ({}, (None, None)),                                                             # no such node: not a Pi 5
    ({"max_current": b"5000\n", "usb_max_current_enable": b"\x01"}, (None, None)),  # text, a short cell: no value
])
def test_the_power_read_takes_the_firmwares_cells_and_nothing_else(tmp_path, files, said):
    """MORE-BUILD-1: a Raspberry Pi 5's firmware writes the supply's
    negotiated current into the device tree as 4-byte big-endian cells; any
    other length, or no file, is no value. The answer is `done` whatever it
    found, its report the node's to read (host_channel.read_power)."""
    power = tmp_path / "power"
    power.mkdir()
    for name, raw in files.items():
        (power / name).write_bytes(raw)
    model = tmp_path / "model"
    model.write_bytes(b"Raspberry Pi 5 Model B Rev 1.0\0")
    report = ha.power_report(power, model)
    assert report == {"v": 1, "model": "Raspberry Pi 5 Model B Rev 1.0",
                      "max_current_ma": said[0], "usb_high": said[1]}
    sys.path.insert(0, str(REPO / "backend"))
    import host_channel
    assert host_channel.read_power(json.dumps(report)) == {
        **{k: report[k] for k in ("model", "max_current_ma", "usb_high")}, "machine": None}


def test_the_power_verb_answers_done_with_its_report_and_has_no_floor(monkeypatch, tmp_path):
    monkeypatch.setattr(ha, "POWER_DIR", tmp_path / "none")
    monkeypatch.setattr(ha, "BOARD_MODEL", tmp_path / "none-model")
    machine = {"poweroff": "yes", "reboot": "yes", "linger": True, "held": []}
    monkeypatch.setattr(ha, "machine_power", lambda: machine)
    state = {}
    for now in (1.0, 2.0):                                   # asked twice in a second: read twice
        outcome, detail, release, report = ha.verb_power(state, now)
        assert (outcome, release) == ("done", None) and "no supply's current" in detail
        assert json.loads(report) == {"v": 1, "model": None, "max_current_ma": None, "usb_high": None,
                                      "machine": machine}
    assert state == {}


def test_the_node_keeps_the_known_fields_of_a_power_report_alone():
    sys.path.insert(0, str(REPO / "backend"))
    import host_channel
    assert host_channel.read_power(None) is None and host_channel.read_power("[]") is None
    assert host_channel.read_power(json.dumps({"v": 2, "max_current_ma": 5000})) is None
    assert host_channel.read_power(json.dumps({"v": 1, "model": "x" * 300, "max_current_ma": True,
                                               "usb_high": 1, "extra": "kept?"})) == {
        "model": "x" * 120, "max_current_ma": None, "usb_high": None, "machine": None}
    assert host_channel.read_power(json.dumps({"v": 1, "max_current_ma": -5})) == {
        "model": None, "max_current_ma": None, "usb_high": None, "machine": None}
    # PI-POWER-1: logind's words alone, a lingering that is True alone, what holds the shutdown bounded
    machine = {"poweroff": "yes", "reboot": ["yes"], "linger": "yes", "suspend": "yes",
               "held": [{"who": "w" * 200, "why": "y" * 300}, {"who": 1, "why": "x"}, "z"] + [{"who": "a", "why": "b"}] * 9}
    assert host_channel.read_power(json.dumps({"v": 1, "machine": machine}))["machine"] == {
        "poweroff": "yes", "reboot": None, "linger": False,
        "held": [{"who": "w" * 80, "why": "y" * 160}, {"who": "a", "why": "b"}]}


# -- the starter -----------------------------------------------------------------

def _install_copy(root: Path, body_text: str = None) -> None:
    """The checkout's body as a starter finds it."""
    (root / "scripts").mkdir(exist_ok=True)
    (root / "scripts" / "host_agent.py").write_text(body_text or BODY.read_text())
    (root / "desktop").mkdir(exist_ok=True)
    for name in ("machine_tier.py", "release_images.py"):
        shutil.copy(REPO / "desktop" / name, root / "desktop" / name)


def _start(root: Path, starter: Path = None, env: dict = None) -> subprocess.CompletedProcess:
    starter = starter or root / "host" / "bin" / ha.STARTER_NAME
    clean = {k: v for k, v in os.environ.items() if not k.startswith("SAUTIUM_HOST")}
    return subprocess.run([str(starter)], env={**clean, **(env or {})}, capture_output=True,
                          text=True, timeout=60)


def test_a_starter_runs_the_body_of_the_checkout_it_sits_in(checkout):
    _install_copy(checkout)
    starter = checkout / "host" / "bin" / ha.STARTER_NAME
    starter.write_bytes(ha.starter_text())
    starter.chmod(0o755)
    (checkout / "run" / "requests" / "unknown").write_text("")
    result = _start(checkout)
    assert result.returncode == 0, result.stderr
    assert list((checkout / "run" / "requests").iterdir()) == []


def test_an_old_starter_runs_a_new_body_and_a_new_starter_an_old_body(checkout):
    newer_body = BODY.read_text().replace("STARTER_API = 1\n", "STARTER_API = 2\n", 1)
    starter = checkout / "host" / "bin" / ha.STARTER_NAME
    # an old starter (interface 1), a body that speaks 2
    _install_copy(checkout, newer_body)
    starter.write_bytes(ha.starter_text(1))
    starter.chmod(0o755)
    assert _start(checkout).returncode == 0
    # a new starter (interface 2, with an addition an old body ignores), the old body
    _install_copy(checkout)
    starter.write_bytes(ha.starter_text(2).replace(b"export SAUTIUM_HOST_STARTER_API\n",
                                                   b"export SAUTIUM_HOST_STARTER_API\n"
                                                   b"SAUTIUM_HOST_STARTER_NEW=1\nexport SAUTIUM_HOST_STARTER_NEW\n"))
    assert _start(checkout).returncode == 0


def _verified(checkout, monkeypatch, at=0.0, runs_ok=1):
    head = "f" * 40
    monkeypatch.setattr(ha, "head", lambda root=None: head)
    return {"installed": {"name": "v0.3.0", "commit": head, "at": at, "runs_ok": runs_ok}}


def test_the_starter_moves_only_after_a_verified_release_ran_healthy_for_its_time(checkout, monkeypatch):
    current, previous, trial = ha._starter_paths(checkout)
    current.write_bytes(b"#!/bin/sh\n# the old starter\n")
    probes = []
    state = _verified(checkout, monkeypatch)
    assert ha.maintain_starter(state, ha.STARTER_AFTER - 1, checkout, lambda: probes.append(1)) is None
    assert ha.maintain_starter({**state, "failed_since_installed": True}, ha.STARTER_AFTER, checkout,
                               lambda: probes.append(1)) is None
    assert ha.maintain_starter({}, ha.STARTER_AFTER, checkout, lambda: probes.append(1)) is None
    # the release's body has not run once since the move
    assert ha.maintain_starter(_verified(checkout, monkeypatch, runs_ok=0), ha.STARTER_AFTER, checkout,
                               lambda: probes.append(1)) is None
    other = {"installed": {**state["installed"], "commit": "e" * 40}}
    assert ha.maintain_starter(other, ha.STARTER_AFTER, checkout, lambda: probes.append(1)) is None
    assert probes == [] and current.read_bytes() == b"#!/bin/sh\n# the old starter\n"
    assert ha.maintain_starter(state, ha.STARTER_AFTER, checkout, lambda: probes.append(1)) == \
        "a new starter is on trial"
    assert probes == [1] and current.read_bytes() == ha.starter_text()
    assert previous.read_bytes() == b"#!/bin/sh\n# the old starter\n" and trial.exists()
    assert ha.maintain_starter(state, ha.STARTER_AFTER + 1, checkout, lambda: probes.append(1)) == \
        "the new starter ran: kept"
    assert not trial.exists() and probes == [1]


def test_the_update_that_moves_the_body_never_moves_the_starter(checkout, monkeypatch):
    """The update records the release at the moment it moved: the starter's
    time starts there, so the same run cannot replace it."""
    current, _, _ = ha._starter_paths(checkout)
    current.write_bytes(b"#!/bin/sh\n# the old starter\n")
    state = _verified(checkout, monkeypatch, at=5000.0)
    assert ha.maintain_starter(state, 5000.0, checkout, lambda: None) is None


def _restore_shell(root: Path) -> str:
    service = ha.units(root)[f"{ha.UNIT}-restore.service"]
    return re.search(r"ExecStart=/bin/sh -c '(.*)'\n", service).group(1)


def test_a_broken_new_starter_comes_back_to_the_old_one_on_its_own(checkout, monkeypatch, tmp_path):
    """What the user manager does with the units: the probe starts the new
    starter, every failed start runs the restore unit (OnFailure=), which
    counts and starts the probe again; after STARTER_TRIES the previous
    starter is back, and it runs."""
    _install_copy(checkout)
    current, previous, trial = ha._starter_paths(checkout)
    current.write_bytes(ha.starter_text())
    current.chmod(0o755)
    good = current.read_bytes()
    broken = b"#!/bin/sh\nexec python3 -I /nowhere/host_agent.py run\n"
    monkeypatch.setattr(ha, "starter_text", lambda api=ha.STARTER_API: broken)
    state = _verified(checkout, monkeypatch)
    probes = []
    assert ha.maintain_starter(state, ha.STARTER_AFTER, checkout, lambda: probes.append(1)) == \
        "a new starter is on trial"
    # A fake systemctl: the restore's "start the probe" is recorded, the loop is the test's
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    calls = bin_dir.parent / "systemctl.calls"
    (bin_dir / "systemctl").write_text(f"#!/bin/sh\necho \"$@\" >> {calls}\n")
    (bin_dir / "systemctl").chmod(0o755)
    shell = _restore_shell(checkout)
    starts = 0
    while starts < 10:
        starts += 1
        result = _start(checkout)
        if result.returncode == 0:
            break
        subprocess.run(["/bin/sh", "-c", shell], check=True, env={"PATH": f"{bin_dir}:/usr/bin:/bin"})
    assert starts == ha.STARTER_TRIES + 1
    assert current.read_bytes() == good
    assert not trial.exists()
    assert calls.read_text().count(f"start --no-block {ha.UNIT}-probe.service") == ha.STARTER_TRIES


def test_the_restore_unit_does_nothing_without_a_trial(checkout, tmp_path):
    current, previous, trial = ha._starter_paths(checkout)
    current.write_bytes(b"current")
    previous.write_bytes(b"previous")
    subprocess.run(["/bin/sh", "-c", _restore_shell(checkout)], check=True,
                   env={"PATH": "/nonexistent"})
    assert current.read_bytes() == b"current"


def test_the_units_watch_the_requests_folder_and_start_the_starter(checkout):
    units = ha.units(checkout)
    for name in (f"{ha.UNIT}.service", f"{ha.UNIT}-probe.service"):
        assert f"StandardError=append:{checkout}/host/agent.log\n" in units[name]
    assert f"DirectoryNotEmpty={checkout}/run/requests\n" in units[f"{ha.UNIT}.path"]
    for name in (f"{ha.UNIT}.service", f"{ha.UNIT}-probe.service"):
        assert f"ExecStart={checkout}/host/bin/{ha.STARTER_NAME}\n" in units[name]
        assert f"OnFailure={ha.UNIT}-restore.service\n" in units[name]
        assert "Type=oneshot" in units[name]
    assert "OnFailure" not in units[f"{ha.UNIT}-restore.service"]


def test_install_makes_the_folders_the_key_the_starter_and_the_units(tmp_path, monkeypatch):
    root = tmp_path / "sautium"
    root.mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(ha, "_run", lambda *a, **k: subprocess.CompletedProcess(a, 0, b"yes", b""))
    calls = []
    ha.install(root, systemctl=lambda *args: calls.append(args))
    assert calls == [("daemon-reload",), ("enable", f"{ha.UNIT}-boot.service"), ("enable", "--now", f"{ha.UNIT}.path")]
    for folder in (root / "host", root / "host" / "bin", root / "run" / "requests"):
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    key = ha.channel_key(root)
    assert stat.S_IMODE((root / "host" / "agent.env").stat().st_mode) == 0o600
    starter = root / "host" / "bin" / ha.STARTER_NAME
    assert starter.read_bytes() == ha.starter_text() and os.access(starter, os.X_OK)
    assert sorted(p.name for p in (tmp_path / "config" / "systemd" / "user").iterdir()) == sorted(ha.units(root))
    ha.install(root, systemctl=lambda *args: None)
    assert ha.channel_key(root) == key


def test_only_a_hand_install_is_told_of_lingering_and_of_making_the_node_again(tmp_path, monkeypatch, capsys):
    """The console setup prints the lingering step among its own root steps
    and starts the node next: said again by the agent's install, the step was
    printed twice, with a line after it that was stale there (PI-NODE-2C F3)."""
    root = tmp_path / "sautium"
    root.mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(ha, "_run", lambda *a, **k: subprocess.CompletedProcess(a, 0, b"no", b""))
    assert ha.install(root, systemctl=lambda *args: None) == 0                 # as the setup calls it
    assert capsys.readouterr().out == f"The host agent is installed for {root}.\n"
    monkeypatch.setattr(ha, "install", lambda root=None, systemctl=None, by_hand=False: print(f"by hand: {by_hand}") or 0)
    assert ha.main(["install"]) == 0 and capsys.readouterr().out == "by hand: True\n"
    monkeypatch.undo()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(ha, "_run", lambda *a, **k: subprocess.CompletedProcess(a, 0, b"no", b""))
    assert ha.install(root, systemctl=lambda *args: None, by_hand=True) == 0
    said = capsys.readouterr().out
    assert "    sudo loginctl enable-linger " in said
    # the node's own file, named where .env names none: a bare command would start the NVIDIA one (FIRST-HOUR-1)
    assert "made again: docker compose -f docker-compose.pi.yml up -d\n" in said
    (root / ".env").write_text("COMPOSE_FILE=docker-compose.pi.yml:docker-compose.override.yml\n")
    assert ha.by_hand_command("up", "-d", root=root) == "docker compose up -d"


def test_install_refuses_root_a_strange_path_and_a_requests_folder_docker_made(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    with pytest.raises(SystemExit, match="not as root"):
        ha.install(tmp_path, systemctl=lambda *a: None)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    spaced = tmp_path / "my music"
    spaced.mkdir()
    with pytest.raises(SystemExit, match="character"):
        ha.install(spaced, systemctl=lambda *a: None)


# -- the compose files ---------------------------------------------------------

def _mounts(spec: dict) -> list:
    out = []
    for volume in spec.get("volumes", []):
        rest, last = volume.rsplit(":", 1)
        source, target = rest.rsplit(":", 1) if last in ("ro", "rw") else (rest, last)
        out.append((source, target, last == "ro"))
    return out


COMPOSE_FILES = ("docker-compose.yml", "docker-compose.wsl.yml", "docker-compose.mac.yml",
                 "docker-compose.pi.yml")


@pytest.mark.parametrize("name", COMPOSE_FILES)
def test_postgres_is_stopped_so_that_it_outlives_the_backends_own_stop(name):
    """At the machine's shutdown Docker stops every container at once, each
    by its own signal and grace. The image stops PostgreSQL by SIGINT — a
    fast shutdown, which cut the backend's connections while it was saving
    (2026-11-23: "DHT: state save failed", "Application shutdown failed").
    SIGTERM is its smart shutdown, which waits for its clients; the grace is
    longer than the backend's, so a backend that hangs is killed first and
    PostgreSQL still ends cleanly (PI-NODE-2D §8.3; shown with two containers
    stopped at once before the files changed)."""
    yaml = pytest.importorskip("yaml")
    services = yaml.safe_load((REPO / name).read_text(encoding="utf-8"))["services"]

    def seconds(value):
        assert str(value).endswith("s") and str(value)[:-1].isdigit(), value
        return int(str(value)[:-1])
    assert services["postgres"]["stop_signal"] == "SIGTERM"
    assert seconds(services["postgres"]["stop_grace_period"]) > seconds(services["backend"]["stop_grace_period"])
    assert "stop_signal" not in services["backend"]            # the backend's handlers are SIGTERM's


@pytest.mark.parametrize("name", COMPOSE_FILES)
def test_the_backends_stop_is_given_the_ceiling_its_seam_may_take(name):
    """The backend's stop waits for a pass inside a model to finish the
    track or batch it is on — minutes on a CPU node (B-293). Every compose
    file gives it the one ceiling (desktop/node_stop.py) before the kill, not
    the fifteen seconds that killed a Pi's instrument pass, and the waits on
    `docker compose` that stop it outlast that ceiling."""
    from desktop import node_stop
    yaml = pytest.importorskip("yaml")
    services = yaml.safe_load((REPO / name).read_text(encoding="utf-8"))["services"]
    assert services["backend"]["stop_grace_period"] == f"{node_stop.STOP_CEILING_S}s"
    assert node_stop.COMPOSE_STOP_TIMEOUT_S > node_stop.STOP_CEILING_S > 15


@pytest.mark.parametrize("name", COMPOSE_FILES)
def test_no_compose_file_mounts_the_code_writable_or_the_agents_folder_at_all(name):
    yaml = pytest.importorskip("yaml")
    spec = yaml.safe_load((REPO / name).read_text())["services"]["backend"]
    mounts = _mounts(spec)
    by_source = {source: ro for source, _, ro in mounts}
    assert by_source["./backend"] is True and by_source["./mcp"] is True
    assert by_source["./desktop"] is True and by_source["./.git"] is True
    for source, target, ro in mounts:
        assert not source.startswith(("./host", "./scripts", "./run/out")), (name, source)
        if source.startswith("./run"):
            assert (source, target, ro) == ("./run/requests", "/run/sautium/requests", False)
        if not ro:
            # every folder the node writes is one of its own, never a folder of the code's
            assert not target.startswith("/app/") or target.startswith("/app/data"), (name, target)
    assert "/app/data" in {t for _, t, ro in mounts if not ro}


@pytest.mark.parametrize("name", COMPOSE_FILES)
def test_every_mount_inside_the_read_only_code_has_its_mount_point_in_the_clone(name):
    """Docker cannot make a mount point inside a read-only folder: a fresh
    clone's start failed on each one the checkout did not ship. /app/data is
    its own source (Docker makes that); anything under it mounts in a
    folder the node writes."""
    yaml = pytest.importorskip("yaml")
    if shutil.which("git") is None or not (REPO / ".git").exists():
        pytest.skip("needs the checkout's git")
    spec = yaml.safe_load((REPO / name).read_text())["services"]["backend"]
    tracked = set(subprocess.run(["git", "ls-files", "backend"], cwd=REPO, capture_output=True, text=True,
                                 check=True).stdout.split())
    for source, target, _ in _mounts(spec):
        if not target.startswith("/app/") or target == "/app/data" or target.startswith("/app/data/"):
            continue
        point = "backend/" + target[len("/app/"):]
        assert any(path.startswith(point + "/") for path in tracked), (name, target)
    assert ("./backend/data", "/app/data", False) in _mounts(spec)


@pytest.mark.parametrize("name", COMPOSE_FILES)
def test_every_folder_a_container_writes_is_ignored_whole_and_holds_no_tracked_file(name):
    """A tracked file in a folder the node writes lets the node make the
    checkout "changed", and an update refuses a changed checkout; a folder
    ignored as `folder/*` beside a keep-file is looked into by git, so a
    `.gitignore` the node puts there could un-ignore what it writes."""
    yaml = pytest.importorskip("yaml")
    if shutil.which("git") is None or not (REPO / ".git").exists():
        pytest.skip("needs the checkout's git")
    spec = yaml.safe_load((REPO / name).read_text())["services"]["backend"]
    for source, _, ro in _mounts(spec):
        if ro or not source.startswith("./"):
            continue
        rel = source[2:]
        tracked = subprocess.run(["git", "ls-files", "--", rel], cwd=REPO, capture_output=True,
                                 text=True, check=True).stdout
        assert tracked == "", (name, source, tracked)
        rule = subprocess.run(["git", "check-ignore", "-v", "--no-index", f"{rel}/probe"], cwd=REPO,
                              capture_output=True, text=True).stdout
        assert rule, (name, source)
        pattern = rule.split("\t")[0].split(":", 2)[2]
        assert pattern.endswith("/") and "*" not in pattern and not pattern.startswith("!"), (name, pattern)


@pytest.mark.parametrize("name", COMPOSE_FILES)
def test_the_lan_only_ports_are_published_on_ipv4_alone(name):
    yaml = pytest.importorskip("yaml")
    spec = yaml.safe_load((REPO / name).read_text())["services"]["backend"]
    if name == "docker-compose.pi.yml":
        assert spec["network_mode"] == "host" and "ports" not in spec
        return
    lan = [p for p in spec["ports"] if "8800" in p or "8830" in p or "8831" in p]
    if name == "docker-compose.yml":
        # The Windows host's file: its LAN forward (netsh portproxy) holds 0.0.0.0 on these ports, so a
        # publish there would keep the backend from starting; they carry no address.
        assert len(lan) == 3 and not any(p.startswith("0.0.0.0:") for p in lan), lan
        return
    assert len(lan) == 3 and all(p.startswith("0.0.0.0:") for p in lan), lan


@pytest.mark.parametrize("name", COMPOSE_FILES)
def test_the_allowed_hosts_reach_the_container(name):
    yaml = pytest.importorskip("yaml")
    env = yaml.safe_load((REPO / name).read_text())["services"]["backend"]["environment"]
    assert env["SAUTIUM_ALLOWED_HOSTS"] == "${SAUTIUM_ALLOWED_HOSTS:-}"


def test_the_linux_file_drops_every_capability_but_the_entrypoints():
    yaml = pytest.importorskip("yaml")
    spec = yaml.safe_load((REPO / "docker-compose.pi.yml").read_text())["services"]
    backend = spec["backend"]
    assert backend["cap_drop"] == ["ALL"]
    assert sorted(backend["cap_add"]) == ["CHOWN", "DAC_OVERRIDE", "SETGID", "SETUID"]
    assert "NET_RAW" not in backend["cap_add"] and "NET_ADMIN" not in backend["cap_add"]
    assert backend["environment"]["UVICORN_PORT"] == 8800
    assert backend["environment"]["POSTGRES_HOST"] == "127.0.0.1"
    assert backend["environment"]["BACKEND_URL"] == "http://127.0.0.1:8800"
    assert spec["postgres"]["ports"] == ["127.0.0.1:5432:5432"]
    assert backend["env_file"] == [{"path": "./host/agent.env", "required": False}]


def test_the_database_is_copied_and_put_back_inside_its_own_container(monkeypatch):
    """The way back is exact: a copy of the whole database (the dump
    loaders' tables too) made beside it while the backend is stopped, renamed
    into place, the live one renamed away first and dropped last. On the Pi a
    clean restore of a dump that leaves those tables out failed on what they
    hold on the rest — a key, then a function their indexes use — and the
    first one left the node down."""
    ran = []

    def fake(args, **kw):
        ran.append(args)
        out = b"music_ai\nmusic_ai_pre_update\npostgres" if any("SELECT datname" in a for a in args) else b""
        return subprocess.CompletedProcess(args, 0, out, b"")

    monkeypatch.setattr(ha, "_run", fake)
    env = {"POSTGRES_DB": "music_ai", "POSTGRES_USER": "musicai"}
    copy = ha._snapshot(Path("/x"), env)
    ha._restore(Path("/x"), env, copy)
    statements = [a[i + 1] for a in ran for i, v in enumerate(a) if v == "-c"]
    ddl = [s for s in statements if not s.startswith("SELECT")]
    assert ddl == ['DROP DATABASE IF EXISTS "music_ai_pre_update"',
                   'CREATE DATABASE "music_ai_pre_update" TEMPLATE "music_ai" STRATEGY FILE_COPY',
                   'DROP DATABASE IF EXISTS "music_ai_failed_update" WITH (FORCE)',
                   'ALTER DATABASE "music_ai" RENAME TO "music_ai_failed_update"',
                   'ALTER DATABASE "music_ai_pre_update" RENAME TO "music_ai"']
    # this node's database container, by its compose project: never a container's global name
    assert all(a[:6] == ["docker", "compose", "-f", ha.COMPOSE_FILE, "exec", "-T"] and a[6:8] == ["postgres", "psql"]
               for a in ran)
    for bad in ('x"; DROP DATABASE y; --', "Music", "a-b", ""):
        with pytest.raises(ha.Refusal):
            ha._snapshot(Path("/x"), {"POSTGRES_DB": bad})


@pytest.mark.parametrize("name", COMPOSE_FILES)
def test_the_databases_health_check_asks_the_maintenance_database_the_agent_works_from(name):
    """Never the node's own database: the update copies that one, and the copy
    holds it against every new connection for minutes (B-259)."""
    yaml = pytest.importorskip("yaml")
    check = yaml.safe_load((REPO / name).read_text(encoding="utf-8"))["services"]["postgres"]["healthcheck"]
    assert check["test"] == ["CMD-SHELL", "pg_isready -U ${POSTGRES_USER:-musicai} -d postgres"]


def _held(admin, template: str, timeout: float = 10.0) -> None:
    """Until a copy holds its template's lock — PostgreSQL tells it no other way."""
    deadline = time.monotonic() + timeout
    with admin.cursor() as cur:
        while time.monotonic() < deadline:
            cur.execute("SELECT 1 FROM pg_locks l JOIN pg_database d ON d.oid = l.objid "
                        "WHERE l.locktype = 'object' AND l.classid = 'pg_database'::regclass "
                        "AND d.datname = %s AND l.mode = 'ShareLock' AND l.granted", (template,))
            if cur.fetchone():
                return
            time.sleep(0.02)
    raise AssertionError(f"no copy holds {template}")


def test_the_copy_holds_its_database_against_new_connections_and_never_the_maintenance_database(monkeypatch):
    """B-259 on a real PostgreSQL: while the update's own copy runs, a new
    connection to the database it copies waits — the check that asked that
    database read unhealthy on the master, the copy being 33 GB — and one to
    the maintenance database, which the compose files' check now asks, does
    not. The agent's statements run one by one against the test server; the
    copy is held mid-way by a lock on pg_database taken just before it, which
    CREATE DATABASE asks for only after its template's (its DROP before asks
    for it first, so the lock cannot be there sooner)."""
    psycopg2 = pytest.importorskip("psycopg2")
    from tests.conftest import PG, _admin, _recreate
    name = "sautium_test_host_agent_copy"
    if not shutil.which("psql") or not _recreate(name, create=True):
        pytest.skip("no PostgreSQL and psql for the copy")
    holder, admin = _admin(), _admin()
    holder.autocommit = False
    creating, locked = threading.Event(), threading.Event()

    def psql(args, **kw):
        # the agent's `compose exec -T postgres psql … -c … -c …`, a statement at a time on the test server
        at, first = args.index("psql"), args.index("-c")
        for statement in args[first + 1::2]:
            if statement.startswith("CREATE DATABASE"):
                creating.set()
                assert locked.wait(30)
            done = subprocess.run(["psql", "-h", PG["host"], "-p", str(PG["port"]), *args[at + 1:first],
                                   "-c", statement], capture_output=True, timeout=kw.get("timeout"), check=True,
                                  env={**os.environ, "PGPASSWORD": PG["password"]})
        return done

    monkeypatch.setattr(ha, "_run", psql)
    env = {"POSTGRES_DB": name, "POSTGRES_USER": PG["user"]}
    copied = []
    copy = threading.Thread(target=lambda: copied.append(ha._snapshot(Path("/x"), env)))
    try:
        copy.start()
        assert creating.wait(30)
        with holder.cursor() as cur:
            cur.execute("LOCK TABLE pg_database IN SHARE MODE")
        locked.set()
        _held(admin, name)
        with pytest.raises(psycopg2.OperationalError, match="timeout"):
            psycopg2.connect(dbname=name, connect_timeout=2, **PG).close()
        psycopg2.connect(dbname="postgres", connect_timeout=2, **PG).close()
        holder.rollback()
        copy.join(60)
        assert copied == [f"{name}_pre_update"]
        psycopg2.connect(dbname=name, connect_timeout=2, **PG).close()
    finally:
        locked.set()
        holder.close()
        copy.join(60)
        with admin.cursor() as cur:
            cur.execute(f'DROP DATABASE IF EXISTS "{name}_pre_update" WITH (FORCE)')
        admin.close()
        _recreate(name, create=False)


FAKE_DOCKER = """#!{python}
import json, os, sys, time
with open(os.environ["FAKE_DOCKER_ASKED"], "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
for line in os.environ["FAKE_DOCKER_EVENTS"].split(";"):
    if line.startswith("sleep "):
        time.sleep(float(line[6:]))
    elif line.startswith("err "):
        sys.exit(print(line[4:], file=sys.stderr) or 1)
    elif line:
        print(line, flush=True)
"""


@pytest.fixture
def events(tmp_path, monkeypatch):
    """Docker as _database_health asks it: the container's id and its health
    by `_run`, and `docker events` a program on PATH printing what the test
    names (`sleep N` a pause), recording how it was asked."""
    folder = tmp_path / "bin"
    folder.mkdir()
    (folder / "docker").write_text(FAKE_DOCKER.format(python=sys.executable))
    (folder / "docker").chmod(0o755)
    asked = tmp_path / "asked"
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_DOCKER_ASKED", str(asked))
    seen = {"health": "healthy", "container": "0123abcd", "looked": []}

    def run(args, **kw):
        if args[-3:] == ["ps", "-q", "postgres"]:
            return subprocess.CompletedProcess(args, 0, (seen["container"] + "\n").encode(), b"")
        if args[:3] == ["docker", "container", "inspect"]:
            seen["looked"].append(time.time())
            return subprocess.CompletedProcess(args, 0, (seen["health"] + "\n").encode(), b"")
        raise AssertionError(args)

    monkeypatch.setattr(ha, "_run", run)

    def stream(health, said):
        seen["health"] = health
        monkeypatch.setenv("FAKE_DOCKER_EVENTS", ";".join(said))
        return seen, lambda: [json.loads(line) for line in asked.read_text().splitlines()] if asked.exists() else []
    return stream


def test_a_database_that_reads_unhealthy_is_followed_by_dockers_events_until_healthy(events, tmp_path):
    seen, asked = events("unhealthy", ["health_status: unhealthy", "health_status: healthy", "sleep 60"])
    started = time.monotonic()
    assert ha._database_health(tmp_path, wait=600) == "healthy"
    assert time.monotonic() - started < 30                  # at the event, never at the stream's end
    (call,) = asked()
    assert call[0] == "events" and call[call.index("--format") + 1] == "{{.Action}}"
    # every change after the look comes, replayed: the stream starts no later than the look
    since, until = float(call[call.index("--since") + 1]), float(call[call.index("--until") + 1])
    assert since <= seen["looked"][0] and until == pytest.approx(since + 600)
    filters = [call[i + 1] for i, word in enumerate(call) if word == "--filter"]
    assert filters == ["container=0123abcd", "event=health_status", "event=die"]


@pytest.mark.parametrize("health, said, read", [
    ("starting", ["health_status: healthy"], "healthy"),
    ("unhealthy", ["die"], "stopped"),
    ("unhealthy", ["health_status: unhealthy", "sleep 1.5"], "unhealthy"),     # the stream ended at its --until
])
def test_what_the_database_reads_at_the_end_of_its_wait(events, tmp_path, health, said, read):
    events(health, said)
    assert ha._database_health(tmp_path, wait=1) == read


@pytest.mark.parametrize("said, words", [
    (["err Error response from daemon: permission denied"], "Error response from daemon: permission denied"),
    ([], "exit 0"),
])
def test_a_health_stream_that_ends_before_its_time_is_a_failure_in_dockers_words(events, tmp_path, said, words):
    events("unhealthy", said)
    with pytest.raises(ha.Refusal, match=f"ended before their time: {words}"):
        ha._database_health(tmp_path, wait=600)


def test_a_health_stream_the_daemon_never_ends_is_ended_by_the_agent(events, tmp_path, monkeypatch):
    monkeypatch.setattr(ha, "EVENTS_GRACE", 1)
    events("starting", ["sleep 60"])
    started = time.monotonic()
    assert ha._database_health(tmp_path, wait=1) == "starting"
    assert time.monotonic() - started < 30


@pytest.mark.parametrize("health", ["healthy", "stopped"])
def test_a_database_that_reads_healthy_or_does_not_run_is_not_waited_for(events, tmp_path, health):
    seen, asked = events(health if health == "healthy" else "", ["sleep 60"])
    if health == "stopped":
        seen["container"] = ""
    assert ha._database_health(tmp_path) == health and asked() == []


def test_the_database_is_started_and_its_health_followed_never_composes_wait(monkeypatch):
    """`up --wait` fails at once on a database that reads unhealthy (compose
    v5.7.1, measured: 0.6 s): the health is Docker's events'."""
    ran = []
    monkeypatch.setattr(ha, "_run", lambda args, **kw: ran.append(args) or subprocess.CompletedProcess(args, 0, b"",
                                                                                                         b""))
    monkeypatch.setattr(ha, "_database_health", lambda root, wait=ha.DATABASE_WAIT: "healthy")
    assert ha._database_up(Path("/x"))
    assert ran == [["docker", "compose", "-f", ha.COMPOSE_FILE, "up", "-d", "--no-recreate", "postgres"]]
    monkeypatch.setattr(ha, "_database_health", lambda root, wait=ha.DATABASE_WAIT: "unhealthy")
    assert not ha._database_up(Path("/x"))

    def unknown(root, wait=ha.DATABASE_WAIT):
        raise ha.Refusal("failed", "docker could not say how the database's container is: no answer")
    monkeypatch.setattr(ha, "_database_health", unknown)
    assert not ha._database_up(Path("/x"))                  # resume's NotReady, never a crash


COMPOSE_SAID = (b"Container sautium-backend Waiting\n"
                b"dependency failed to start: container sautium-postgres is unhealthy\n")


UP_SAID = ("docker compose up said: Container sautium-backend Waiting / dependency failed to start: "
           "container sautium-postgres is unhealthy")


@pytest.mark.parametrize("health, up, said", [
    ("healthy", 0, None),
    ("stopped", 0, None),                         # compose starts it: a fresh container reads `starting`
    ("healthy", 1, UP_SAID),
    # still unhealthy after the wait: started all the same — where its configuration moved, the `up` makes
    # it again — and the words name both
    ("unhealthy", 0, None),
    ("unhealthy", 1, "the database's container read unhealthy after a wait of up to 10 minutes; " + UP_SAID),
    (ha.Refusal("failed", "no answer"), 1, "the database's container read unknown (no answer) after a wait of up "
                                           "to 10 minutes; " + UP_SAID),
])
def test_the_node_is_started_once_its_database_reads_healthy(monkeypatch, health, up, said):
    ran = []
    monkeypatch.setattr(ha, "_run", lambda args, **kw: ran.append(args) or subprocess.CompletedProcess(
        args, up, b"", COMPOSE_SAID))

    def read(root, wait=ha.DATABASE_WAIT):
        if isinstance(health, ha.Refusal):
            raise health
        return health
    monkeypatch.setattr(ha, "_database_health", read)
    monkeypatch.setattr(ha, "_through_steps", lambda root: False)      # its own tests' below
    assert ha._healthy(Path("/x")) == said
    assert [args[4:6] for args in ran] == [["up", "-d"]]


@pytest.fixture
def slow_start(checkout, tmp_path, monkeypatch):
    """A start compose gave up on: `up --wait` fails, the container runs and
    does not read healthy yet, and the database answers what the test says —
    each asking takes the next word, the last one stays. An `up` asked again
    finds the node up, unless it is `broken`."""
    folder = tmp_path / "bin"
    folder.mkdir()
    (folder / "docker").write_text(FAKE_DOCKER.format(python=sys.executable))
    (folder / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_DOCKER_ASKED", str(tmp_path / "asked"))
    (checkout / ".env").write_text("POSTGRES_USER=me\nPOSTGRES_DB=mine\n")
    seen = {"word": ["t"], "health": "unhealthy", "restarts": "0", "container": "0123abcd", "asked": [], "ups": [],
            "broken": False}

    def run(args, **kw):
        def said(text, code=0, err=b""):
            return subprocess.CompletedProcess(args, code, text.encode(), err)
        if "up" in args:
            seen["ups"].append(args[args.index("up") + 1:])
            return said("") if len(seen["ups"]) > 1 and not seen["broken"] else said("", 1, COMPOSE_SAID)
        if args[-3:] == ["ps", "-q", "backend"]:
            return said(seen["container"] + "\n")
        if args[:3] == ["docker", "container", "inspect"]:
            return said(seen["restarts" if args[-2] == "{{.RestartCount}}" else "health"] + "\n")
        if "psql" in args:
            seen["asked"].append(args[args.index("psql"):])
            word = seen["word"].pop(0) if len(seen["word"]) > 1 else seen["word"][0]
            if isinstance(word, Exception):
                raise word
            return said(word + "\n")
        raise AssertionError(args)
    monkeypatch.setattr(ha, "_run", run)
    monkeypatch.setattr(ha, "_database_health", lambda root, wait=ha.DATABASE_WAIT: "healthy")

    def stream(*said, **changed):
        seen.update(changed)
        monkeypatch.setenv("FAKE_DOCKER_EVENTS", ";".join(said))
        return seen
    return stream


@pytest.mark.parametrize("start", ["_healthy", "_healthy_unchanged"])
def test_a_start_whose_one_time_step_is_at_work_is_followed_until_it_answers(slow_start, checkout, start):
    """B-618: a step of an hour on a large library was taken back under."""
    seen = slow_start("health_status: unhealthy", "health_status: healthy", "sleep 60")
    started = time.monotonic()
    assert getattr(ha, start)(checkout) is None
    assert time.monotonic() - started < 30                      # at the event, never at the stream's end
    assert len(seen["ups"]) == 2 and seen["ups"][0] == seen["ups"][1]      # compose has the last word
    (asked,) = seen["asked"]
    assert asked[asked.index("-U") + 1] == "me" and asked[asked.index("-d") + 1] == "mine"


def test_the_steps_word_is_asked_again_while_the_start_is_followed(slow_start, checkout, monkeypatch):
    """A step that stops saying it works is a node that hangs: the start is
    given up then, in compose's words."""
    monkeypatch.setattr(ha, "STEPS_FRESH", 1)
    seen = slow_start("sleep 1.2", word=["t", "t", "f"])
    assert ha._healthy(checkout) == UP_SAID
    assert len(seen["asked"]) == 3
    seen["word"], told = ["t", "t", "f"], []
    assert ha._through_steps(checkout, lambda: told.append(len(seen["asked"]))) is False
    assert told == [4]                                          # heard once, as it is first said
    seen["word"] = ["f"]
    assert ha._through_steps(checkout, lambda: 1 / 0) is False


@pytest.mark.parametrize("said, changed", [
    (["sleep 60"], {"word": ["f"]}),                            # no step at work: a node that hangs
    (["sleep 60"], {"word": [""]}),
    (["sleep 60"], {"word": [ha.Refusal("failed", "the database does not answer")]}),
    (["sleep 60"], {"word": [subprocess.TimeoutExpired(["docker"], 60)]}),
    (["die", "sleep 60"], {}),                                  # it died at its step
    (["sleep 60"], {"restarts": "3"}),                          # … and began it anew, which reads at work
    (["sleep 60"], {"container": ""}),
])
def test_a_start_no_step_is_at_work_in_is_given_up_at_once(slow_start, checkout, said, changed):
    slow_start(*said, **changed)
    started = time.monotonic()
    assert ha._healthy(checkout) == UP_SAID
    assert time.monotonic() - started < 30


def test_an_up_that_failed_before_it_reached_the_node_is_no_start(slow_start, checkout):
    """The container of before reads healthy, a step of its own start a few
    minutes behind it, and compose could not do what it was asked."""
    slow_start(health="healthy", broken=True)
    assert ha._healthy(checkout) == UP_SAID


def test_a_step_is_followed_for_a_time_that_ends(slow_start, checkout, monkeypatch):
    monkeypatch.setattr(ha, "STEPS_FRESH", 1)
    monkeypatch.setattr(ha, "STEPS_WAIT", 2)
    slow_start("sleep 1.2")
    started = time.monotonic()
    assert ha._healthy(checkout) == UP_SAID
    assert time.monotonic() - started < 30


def test_what_the_steps_session_says_is_read_off_the_nodes_database(scratch_dsn):
    """The question the waiters ask, on a real database: the steps' session
    and work in this database, or a step recorded done just now."""
    migrate = (REPO / "backend" / "db_migrate.py").read_text(encoding="utf-8")
    assert f'STEPS_APP = "{ha.STEPS_APP}"' in migrate
    assert "psycopg2.connect(settings.database_url, application_name=STEPS_APP)" in migrate
    psycopg2 = pytest.importorskip("psycopg2")

    def session(name="", database=None):
        conn = psycopg2.connect(scratch_dsn, application_name=name)
        conn.autocommit = True
        sessions.append(conn)
        return conn.cursor()
    sessions = []
    try:
        ask = session()

        def at_work(fresh=ha.STEPS_FRESH):
            held, ha.STEPS_FRESH = ha.STEPS_FRESH, fresh
            try:
                ask.execute(ha._steps_sql())
                return ask.fetchone()[0]
            finally:
                ha.STEPS_FRESH = held
        ask.execute("UPDATE _schema_migrations SET applied_at = now() - interval '1 day'")
        assert at_work() is False                               # a node that serves, or hangs
        ask.execute("UPDATE _schema_migrations SET applied_at = now() "
                    "WHERE filename = (SELECT max(filename) FROM _schema_migrations)")
        assert at_work() is True                                # the last step ended a moment ago
        ask.execute("UPDATE _schema_migrations SET applied_at = now() - interval '1 day'")
        other = session("a pass of the node")
        assert at_work() is False                               # work, and no step
        steps = session(ha.STEPS_APP)
        steps.execute("SELECT 1")
        assert at_work() is True
        time.sleep(1.2)
        assert at_work(fresh=1) is False                        # the steps' session is there and nothing moves
        other.execute("SELECT 1")
        assert at_work(fresh=1) is True                         # a step that works on a connection of its own
        # The step's own record names its end: the runner looks for the mark first, and
        # that opens the transaction it is written in
        db_migrate = pytest.importorskip("db_migrate")
        runner = psycopg2.connect(scratch_dsn)
        sessions.append(runner)
        assert not db_migrate._marked(runner, "a_step_v1")
        time.sleep(1.2)
        steps.connection.close()
        db_migrate._mark(runner, "a_step_v1")
        ask.execute("SELECT clock_timestamp()::timestamp - applied_at < interval '1 second' FROM _schema_migrations "
                    "WHERE filename = 'a_step_v1'")
        assert ask.fetchone()[0] is True and at_work() is True
        ask.execute("DELETE FROM _schema_migrations WHERE filename = 'a_step_v1'")
        assert at_work() is False
        steps = session(ha.STEPS_APP)
        # a statement that runs is work however long; one that waits for a lock is not
        ask.execute("SELECT pg_advisory_lock(618)")
        for statement, expected in (("SELECT pg_sleep(4)", True), ("SELECT pg_advisory_lock(618)", False)):
            runs = threading.Thread(target=steps.execute, args=(statement,))
            runs.start()
            time.sleep(1.5)
            assert at_work(fresh=1) is expected, statement
            if not expected:
                ask.execute("SELECT pg_advisory_unlock(618)")
            runs.join(30)
    finally:
        for conn in sessions:
            conn.close()


def test_a_way_back_that_leaves_the_node_down_says_its_step_and_composes_words(checkout, monkeypatch):
    _Update(checkout, monkeypatch, healthy=(False, False))
    outcome, detail, _, _ = ha.verb_update({}, 1000.0, checkout)
    assert outcome == "failed"
    assert detail.startswith("Sautium 0.3.0 did not come up healthy (docker compose up said: ")
    assert ("the node is down: the way back's last step, its start, failed — docker compose up said: container "
            "sautium-backend is unhealthy") in detail


def test_a_way_back_whose_start_runs_out_of_its_time_says_so_and_keeps_its_steps(checkout, monkeypatch):
    up = _Update(checkout, monkeypatch, healthy=(False,))

    def start(root):
        if "back" in up.calls:
            raise subprocess.TimeoutExpired(["docker", "compose", "up"], 2500)
        return "docker compose up said: container sautium-backend is unhealthy"
    monkeypatch.setattr(ha, "_healthy", start)
    state = {}
    outcome, detail, _, _ = ha.verb_update(state, 1000.0, checkout)
    assert outcome == "failed" and "its start, failed — TimeoutExpired: Command '['docker', 'compose', 'up']' " \
                                   "timed out after 2500 seconds" in detail
    assert state["update_failed"]["commit"] == "c" * 40


def test_a_way_back_cut_short_after_its_renames_renames_nothing_more(monkeypatch):
    """A way back interrupted after its renames is resumed: the copy is in
    place already, and the failed release's database stays beside it."""
    ran = []

    def fake(args, **kw):
        ran.append(args)
        out = b"music_ai\nmusic_ai_failed_update\npostgres" if any("SELECT datname" in a for a in args) else b""
        return subprocess.CompletedProcess(args, 0, out, b"")

    monkeypatch.setattr(ha, "_run", fake)
    ha._restore(Path("/x"), {"POSTGRES_DB": "music_ai"}, "music_ai_pre_update")
    assert len(ran) == 1


@pytest.mark.parametrize("statements", [0, 1, 2, 3, 4], ids=["before it", "older dropped", "sessions closed",
                                                             "live renamed away", "copy in place"])
def test_a_way_back_cut_after_each_statement_keeps_what_the_failed_release_wrote(monkeypatch, statements):
    """OWNER-DATA-1, E7, on a real PostgreSQL. The first try is cut after so
    many statements; the agent's next one ends in the same place wherever
    that was: the copy under the node's name, the failed release's database
    kept beside it. Cut between the renames, the second try dropped it."""
    psycopg2 = pytest.importorskip("psycopg2")
    from tests.conftest import PG, _admin
    admin = _admin()
    if not shutil.which("psql") or admin is None:
        pytest.skip("no PostgreSQL and psql for the way back")
    name = "sautium_test_way_back"
    copy, failed = f"{name}_pre_update", f"{name}_failed_update"
    left = [statements]

    class Cut(Exception):
        pass

    def psql(args, **kw):
        at, first = args.index("psql"), args.index("-c")
        for statement in args[first + 1::2]:
            if statement.startswith("SELECT datname"):
                pass                                    # what is there: asked before the first of them
            elif left[0] == 0:
                raise Cut
            else:
                left[0] -= 1
            done = subprocess.run(["psql", "-h", PG["host"], "-p", str(PG["port"]), *args[at + 1:first],
                                   "-c", statement], capture_output=True, timeout=60, check=True,
                                  env={**os.environ, "PGPASSWORD": PG["password"]})
        return done

    def says() -> dict:
        out = {}
        for db in (name, copy, failed):
            try:
                conn = psycopg2.connect(dbname=db, **PG)
            except psycopg2.OperationalError:
                continue
            with conn.cursor() as cur:
                cur.execute("SELECT v FROM which")
                out[db] = cur.fetchone()[0]
            conn.close()
        return out
    monkeypatch.setattr(ha, "_run", psql)
    env = {"POSTGRES_DB": name, "POSTGRES_USER": PG["user"]}
    try:
        with admin.cursor() as cur:
            for db, which in ((name, "the failed release's"), (copy, "before the update"),
                              (failed, "an earlier update's")):
                cur.execute(f'DROP DATABASE IF EXISTS "{db}" WITH (FORCE)')
                cur.execute(f'CREATE DATABASE "{db}"')
                conn = psycopg2.connect(dbname=db, **PG)
                with conn, conn.cursor() as c:
                    c.execute("CREATE TABLE which AS SELECT %s::text AS v", (which,))
                conn.close()
        if statements < 4:
            with pytest.raises(Cut):
                ha._restore(Path("/x"), env, copy)
        left[0] = 99
        for _ in range(2):              # the next try, and one more
            ha._restore(Path("/x"), env, copy)
            assert says() == {name: "before the update", failed: "the failed release's"}
    finally:
        with admin.cursor() as cur:
            for db in (name, copy, failed):
                cur.execute(f'DROP DATABASE IF EXISTS "{db}" WITH (FORCE)')
        admin.close()


def test_an_answer_the_node_did_not_take_is_said_first_at_the_next_run(checkout, node, monkeypatch):
    handler, api = node
    monkeypatch.setenv("SAUTIUM_HOST_STARTER_API", "1")
    (checkout / "run" / "requests" / "update").write_text("")
    ha.run(checkout, "http://127.0.0.1:9", now=10.0, verbs={"update": lambda s, n, r, **_: ("undone", "back", "v0.3.0", None)},
           start_probe=lambda: None)
    assert ha.load_state(checkout)["unsent"] == {"update": ["undone", "back", "v0.3.0"]}
    (checkout / "run" / "requests" / "check").write_text("")
    ha.run(checkout, api, now=20.0, verbs={"check": lambda s, n, r: ("current", "x", None, None)},
           start_probe=lambda: None)
    assert [(json.loads(b)["verb"], json.loads(b)["replayed"]) for _, _, b in handler.seen] == \
        [("update", True), ("check", False)]        # the earlier run's, said again: no answer to this one
    assert "unsent" not in ha.load_state(checkout)


def test_a_power_read_the_node_did_not_take_is_never_said_again(checkout, monkeypatch):
    """Review round 1 (H1): a read is of its moment and a replay carries no
    report — said at the next run it would date the last read as new. The
    node asks again at its next start."""
    monkeypatch.setenv("SAUTIUM_HOST_STARTER_API", "1")
    (checkout / "run" / "requests" / "power").write_text("")
    report = json.dumps({"v": 1, "model": "Raspberry Pi 5", "max_current_ma": 3000, "usb_high": False})
    ha.run(checkout, "http://127.0.0.1:9", now=10.0, verbs={"power": lambda s, n, r: ("done", "read", None, report)},
           start_probe=lambda: None)
    assert "unsent" not in ha.load_state(checkout)


def test_a_starter_the_restore_unit_put_back_is_never_tried_again(checkout, monkeypatch):
    """The probe failed it three times and the restore unit put the previous
    one back: the body must not install the same starter at its next run (a
    loop of trials, the review's probe)."""
    current, previous, trial = ha._starter_paths(checkout)
    current.write_bytes(b"#!/bin/sh\n# the old starter\n")
    state = _verified(checkout, monkeypatch)
    assert ha.maintain_starter(state, ha.STARTER_AFTER, checkout, lambda: None) == "a new starter is on trial"
    # what the restore unit does after the third failed start
    os.replace(previous, current)
    trial.unlink()
    assert "not tried again" in ha.maintain_starter(state, ha.STARTER_AFTER + 1, checkout, lambda: None)
    assert ha.maintain_starter(state, ha.STARTER_AFTER + 2, checkout, lambda: None) is None
    assert current.read_bytes() == b"#!/bin/sh\n# the old starter\n"


def test_a_good_run_counts_for_the_installed_release_and_a_failed_one_stops_the_starters_move(
        checkout, node, monkeypatch):
    handler, api = node
    monkeypatch.setenv("SAUTIUM_HOST_STARTER_API", "1")
    ha.save_state({"installed": {"name": "v0.3.0", "commit": "f" * 40, "at": 0.0, "runs_ok": 0}}, checkout)
    (checkout / "run" / "requests" / "check").write_text("")
    ha.run(checkout, api, now=10.0, verbs={"check": lambda s, n, r: ("current", "x", None, None)},
           start_probe=lambda: None)
    assert ha.load_state(checkout)["installed"]["runs_ok"] == 1
    (checkout / "run" / "requests" / "check").write_text("")
    ha.run(checkout, api, now=20.0, verbs={"check": lambda s, n, r: ("failed", "x", None, None)},
           start_probe=lambda: None)
    assert ha.load_state(checkout)["failed_since_installed"] is True


def test_a_verbs_unexpected_error_is_an_answer_with_its_trace_in_the_log(checkout, node, monkeypatch, capfd):
    handler, api = node
    monkeypatch.setenv("SAUTIUM_HOST_STARTER_API", "1")
    (checkout / "run" / "requests" / "check").write_text("")

    def broken(state, now, root):
        raise KeyError("offered")

    assert ha.run(checkout, api, now=10.0, verbs={"check": broken}, start_probe=lambda: None) == 0
    assert json.loads(handler.seen[0][2])["outcome"] == "failed"
    assert "Traceback" in capfd.readouterr().err


def test_the_body_answers_its_selftest(checkout):
    _install_copy(checkout)
    env = {k: v for k, v in os.environ.items() if not k.startswith("SAUTIUM_HOST")}
    body = checkout / "scripts" / "host_agent.py"
    assert subprocess.run([sys.executable, "-I", str(body), "selftest"], env=env).returncode == 2
    assert subprocess.run([sys.executable, "-I", str(body), "selftest"],
                          env={**env, "SAUTIUM_HOST_STARTER_API": "1"}).returncode == 0
    # a release without the table its own next update sizes PostgreSQL by cannot update: not kept
    (checkout / "desktop" / "machine_tier.py").unlink()
    assert subprocess.run([sys.executable, "-I", str(body), "selftest"], capture_output=True,
                          env={**env, "SAUTIUM_HOST_STARTER_API": "1"}).returncode != 0


IMAGE_INPUTS = ["Dockerfile.mac", "agents/claude-code", "node_user.py", "requirements-ml.txt", "requirements.txt"]
IMAGE_DIGEST = "sha256:" + "cd" * 32
REGISTRY, MIRROR = "ghcr.io/someone/sautium-node", "registry.example/mirror/sautium-node"
NAMED, NAMED_AT_MIRROR = f"{REGISTRY}@{IMAGE_DIGEST}", f"{MIRROR}@{IMAGE_DIGEST}"


def _image_list(**changed) -> bytes:
    """A release's image list for the tree _Update answers for, naming the
    image of the install _Update is (.env holds no choice: m1-a1-s1)."""
    images = ha.release_images()
    ids = {f"backend/{path}": f"{n:040x}" for n, path in enumerate(IMAGE_INPUTS, 1)}
    listed = {"format": 1, "context": "backend", "dockerfile": "Dockerfile.mac", "inputs": IMAGE_INPUTS,
              "runtime": images.runtime_key("backend", IMAGE_INPUTS, ids.get), "registries": [REGISTRY, MIRROR],
              "images": {"m1-a1-s1": {"digest": IMAGE_DIGEST, "bytes": {"amd64": 1_400_000_000,
                                                                         "arm64": 1_450_000_000}}}}
    listed.update(changed)
    return json.dumps(listed).encode()


class _Update:
    """verb_update with git, docker and the survey replaced by a record of
    what they were asked: the order of the steps, and what a failure at each
    one leaves."""

    def __init__(self, checkout, monkeypatch, *, fail_at=None, healthy=(True,), body_ok=True, logs=None,
                 ram_gib=16, database="up", free=(1 << 40,), left=0, images=None, here=(), served=(),
                 wrong=None, docker_free=1 << 40):
        self.calls, self.fail_at, self.healthy, self.root = [], fail_at, list(healthy), checkout
        self.logs = logs
        # The offered release's image list (None: it has none), the tree it
        # is read against, and the registry's side: the references this
        # machine holds, the ones a pull is served, and what Docker says of
        # one where that is not what the list names
        self.images, self.here, self.served, self.wrong = images, set(here), set(served), wrong or {}
        self.ids = {f"backend/{path}": f"{n:040x}" for n, path in enumerate(IMAGE_INPUTS, 1)}
        monkeypatch.setattr(ha, "docker_free", lambda root=None: docker_free)
        # The database's container as the update finds it — "up", "stopped"
        # (it starts when asked) or "down" (it does not) —, what its volume
        # has free at each asking (the last one from then on), and the size
        # of what earlier updates left beside the database
        self.database, self.free, self.left = database, list(free), left
        tier = ha.machine_tier()
        tier.machine_memory_kib = lambda: int(ram_gib * 1024 ** 2)
        monkeypatch.setattr(ha, "machine_tier", lambda: tier)
        (checkout / ".env").write_text("POSTGRES_DB=music_ai\nSAUTIUM_BACKEND_IMAGE=sautium-backend:v0.2.0-old\n")
        offered = {"name": "v0.3.0", "commit": "c" * 40}
        monkeypatch.setattr(ha, "survey", lambda root=None: {"head": "a" * 40, "installed": None, "offered": offered,
                                                            "rewrite": None, "refused": [], "fork": None})
        monkeypatch.setattr(ha, "leftovers", lambda root=None: [])
        # The checkout: the release it is at, and whether a move was begun
        # there and not put back
        self.at, self.cut = "a" * 40, False
        monkeypatch.setattr(ha, "head", lambda root=None: self.at)
        monkeypatch.setattr(ha, "_body_answers", lambda root: body_ok)
        monkeypatch.setattr(ha, "_front_restarted", lambda root, old, new: None)
        self.started = False

        def healthy(root):
            self.started = True
            up = self.healthy.pop(0) if self.healthy else True
            return None if up else "docker compose up said: container sautium-backend is unhealthy"
        monkeypatch.setattr(ha, "_healthy", healthy)
        # Docker's word on the database's health is _database_health's own tests'
        monkeypatch.setattr(ha, "_database_health", lambda root, wait=ha.DATABASE_WAIT: "healthy")
        monkeypatch.setattr(ha, "_run", self.run)
        monkeypatch.setattr(ha.subprocess, "Popen", self.popen)

    def step(self, name):
        self.calls.append(name)
        if name == self.fail_at:
            raise ha.Refusal("failed", f"{name} failed")

    def image(self, args):
        """Docker and git as the image's road asks them."""
        words = [word for word in args[1:] if not word.startswith("--")]
        if args[:2] == ["git", "show"] and args[2].endswith(":desktop/release_images.json"):
            return subprocess.CompletedProcess(args, 0 if self.images is not None else 128, self.images or b"", b"")
        if args[:2] == ["git", "rev-parse"] and ":" in args[-1] and args[-1].split(":")[0] == "c" * 40:
            found = self.ids.get(args[-1].split(":", 1)[1])
            return subprocess.CompletedProcess(args, 0 if found else 1, (found or "").encode(), b"")
        if args[0] != "docker":
            return None
        if words[:2] == ["context", "inspect"]:
            return subprocess.CompletedProcess(args, 0, b"unix:///var/run/docker.sock\n", b"")
        if "pull" in words:
            # nobody's sign-in, the person's own daemon
            assert args[1:5] == ["--config", str(self.root / "host" / "docker"), "--host",
                                 "unix:///var/run/docker.sock"]
            reference = words[-1]
            self.step("pull " + reference.split("@")[0])
            if reference in self.served:
                self.here.add(reference)
                return subprocess.CompletedProcess(args, 0, b"", b"")
            return subprocess.CompletedProcess(args, 1, b"", b"Error response from daemon: no such host\n")
        if words[:2] == ["image", "inspect"] and "@" in words[-1]:
            reference = words[-1]
            if reference not in self.here:
                return subprocess.CompletedProcess(args, 1, b"", b"No such image")
            said = self.wrong.get(reference) or json.dumps([{
                "RepoDigests": [reference], "Config": {"Labels": {
                    "org.sautium.runtime": json.loads(self.images)["runtime"], "org.sautium.variant": "m1-a1-s1"}}}])
            return subprocess.CompletedProcess(args, 0, said.encode(), b"")
        if words[:2] == ["image", "rm"] and "@" in words[2]:
            self.calls.append("rm " + words[2])
            self.here.discard(words[2])
            return subprocess.CompletedProcess(args, 0, b"", b"")
        if words[0] == "tag":
            self.calls.append(f"tag {words[1].split('@')[0]} {words[2]}")
            return subprocess.CompletedProcess(args, 0, b"", b"")
        return None

    def run(self, args, **kw):
        joined = " ".join(args)
        answered = self.image(list(args))
        if answered is not None:
            return answered
        if self.logs is not None:
            if "logs --no-color" in joined:
                assert kw.get("stderr") == subprocess.STDOUT     # one stream, in the order it was printed
                self.calls.append("log")
                return subprocess.CompletedProcess(args, 0, self.logs, None)
            if "rm -f backend" in joined:
                self.calls.append("rm")
        if "ps --status running -q postgres" in joined:
            if self.database == "unknown":
                raise ha.Refusal("failed", "docker compose failed: the daemon did not answer")
            return subprocess.CompletedProcess(args, 0, b"0123abcd\n" if self.database == "up" else b"", b"")
        if joined.endswith("up -d --no-recreate postgres"):
            # a running database's container is never made again here
            if self.database != "up":
                self.calls.append("db-start")
            return subprocess.CompletedProcess(args, 1 if self.database == "down" else 0, b"", b"")
        if "stop postgres" in joined:
            self.calls.append("db-stop")
            return subprocess.CompletedProcess(args, 0, b"", b"")
        if "pg_database_size('music_ai')" in joined:
            assert "datname IN ('music_ai_pre_update', 'music_ai_failed_update')" in joined
            self.step("room")
            return subprocess.CompletedProcess(args, 0, b"%d|%d\n" % (10 << 30, self.left), b"")
        if "df -B1" in joined:
            free = self.free.pop(0) if len(self.free) > 1 else self.free[0]
            return subprocess.CompletedProcess(args, 0, b"Avail\n%d\n" % free, b"")
        if "status --porcelain" in joined and kw.get("env"):     # _whole_at, which takes no lock of git's
            return subprocess.CompletedProcess(args, 0, b" M backend/main.py\n" if self.cut else b"", b"")
        for needle, name in (("stop backend", "stop"), ("CREATE DATABASE", "copy"),
                             ("RENAME TO", "restore"), ("checkout --quiet --detach", "move"),
                             ("checkout --quiet --force --detach", "back"), ("docker build", "build"),
                             ("SELECT datname", "databases"), ("status --porcelain", "status"),
                             ("WITH (FORCE)", "clear")):
            if needle in joined:
                self.cut = self.cut or name == "move"
                self.step(name)
                if name in ("move", "back"):
                    self.at, self.cut = args[-1], False
                out = b"music_ai music_ai_pre_update" if name == "databases" else b""
                return subprocess.CompletedProcess(args, 0, out, b"")
        return subprocess.CompletedProcess(args, 0, b"", b"")

    def popen(self, args, **kw):
        class Archive:
            stdout = type("S", (), {"close": lambda self: None})()
            returncode = 0

            def wait(self):
                return 0
        return Archive()


def test_an_update_moves_with_its_database_copied_first(checkout, monkeypatch):
    up = _Update(checkout, monkeypatch)
    state = {}
    outcome, detail, release, _ = ha.verb_update(state, 1000.0, checkout)
    assert (outcome, release) == ("updated", "v0.3.0")
    # the room for the copy asked before the build, and again after it: the image lands on the same disk
    assert up.calls == ["room", "status", "build", "room", "clear", "stop", "copy", "move"]
    assert "moving" not in state and state["installed"]["commit"] == "c" * 40
    assert ha.read_env(checkout / ".env")["SAUTIUM_BACKEND_IMAGE"] == "sautium-backend:v0.3.0-cccccccccccc"


def _telling(up):
    return lambda stage, size=None: up.calls.append(f"say {stage}" + (f" {size}" if size else ""))


def test_an_update_tells_each_stage_as_it_enters_it_and_measures_the_nodes_time_away(checkout, monkeypatch):
    """B-412: the node hears each stage while it runs — the signature
    checked, the image built here, the stop, said before the node goes — and
    the update keeps what it measured of the database's copy and of the rest
    of the node's time away, the next update's expected length."""
    up = _Update(checkout, monkeypatch)
    state = {}
    assert ha.verb_update(state, 1000.0, checkout, say=_telling(up))[0] == "updated"
    assert up.calls == ["room", "say verify", "status", "say build", "build", "room", "clear", "say stop", "stop",
                        "copy", "move"]
    times = state[ha.UPDATE_TIMES]
    assert set(times) == {"copied_bytes", "copy_seconds", "restart_seconds"}
    assert times["copied_bytes"] == 10 << 30 and times["copy_seconds"] >= 0 and times["restart_seconds"] >= 0


def test_a_download_is_told_with_its_size_at_most(checkout, monkeypatch):
    up = _Update(checkout, monkeypatch, images=_image_list(), served=[NAMED])
    assert ha.verb_update({}, 1000.0, checkout, say=_telling(up))[0] == "updated"
    size = json.loads(_image_list())["images"]["m1-a1-s1"]["bytes"][ha.release_images().architecture()]
    assert up.calls[up.calls.index(f"say download {size}") + 1] == f"pull {REGISTRY}"
    assert "say build" not in up.calls


def test_a_start_that_failed_measures_no_start_and_keeps_the_last_one(checkout, monkeypatch):
    up = _Update(checkout, monkeypatch, healthy=(False, True))
    state = {ha.UPDATE_TIMES: {"copied_bytes": 1 << 30, "copy_seconds": 9.0, "restart_seconds": 61.0}}
    assert ha.verb_update(state, 1000.0, checkout, say=_telling(up))[0] == "undone"
    times = state[ha.UPDATE_TIMES]
    assert times["copied_bytes"] == 10 << 30 and times["copy_seconds"] < 9.0
    assert times["restart_seconds"] == 61.0


def test_an_update_refused_before_the_stop_tells_no_stop(checkout, monkeypatch):
    """The room for the copy gone with the image built: refused with the
    node running — it was told the build, never the stop."""
    up = _Update(checkout, monkeypatch, free=(1 << 40, 1 << 30))
    with pytest.raises(ha.Refusal, match="no room for its copy"):
        ha.verb_update({}, 1000.0, checkout, say=_telling(up))
    assert up.calls[:5] == ["room", "say verify", "status", "say build", "build"]
    assert "say stop" not in up.calls and "stop" not in up.calls


def test_the_stages_reach_the_node_signed_and_one_it_did_not_take_is_never_said_again(checkout, node, monkeypatch):
    """A stage is told on the answer's path, signed with the channel's key;
    one the node did not take is lost, never replayed nor the update's
    failure; the update's answer says what it measured here."""
    handler, api = node
    monkeypatch.setenv("SAUTIUM_HOST_STARTER_API", "1")
    (checkout / "run" / "requests" / "update").write_text("")
    measured = {"copied_bytes": 1 << 30, "copy_seconds": 6.0, "restart_seconds": 70.0}

    def update(state, now, root, say):
        say("download", 2_700_000_000)
        handler.status = 500
        say("stop")
        handler.status = 200
        state[ha.UPDATE_TIMES] = measured
        return "updated", "moved to Sautium 0.3.0", "v0.3.0", None
    assert ha.run(checkout, api, now=10.0, verbs={"update": update}, start_probe=lambda: None) == 0
    bodies = [json.loads(body) for _, _, body in handler.seen]
    assert bodies[:2] == [{"verb": "update", "stage": "download", "size": 2_700_000_000, "root": str(checkout)},
                          {"verb": "update", "stage": "stop", "size": None, "root": str(checkout)}]
    assert (bodies[2]["outcome"], bodies[2]["times"]) == ("updated", measured)
    path, headers, body = handler.seen[0]
    sys.path.insert(0, str(REPO / "backend"))
    import auth_hmac
    assert path == ha.ANSWER_PATH and hmac.compare_digest(headers["X-Sautium-Sig"], auth_hmac.sign(
        KEY.encode(), "POST", ha.ANSWER_PATH, headers["X-Sautium-Ts"], body, headers["X-Sautium-Nonce"]))
    state = ha.load_state(checkout)
    assert "unsent" not in state and "failed_since_installed" not in state
    # the next run says nothing of the stage it lost
    handler.seen.clear()
    (checkout / "run" / "requests" / "check").write_text("")
    ha.run(checkout, api, now=20.0, verbs={"check": lambda s, n, r: ("current", "x", None, None)},
           start_probe=lambda: None)
    assert [json.loads(body).get("stage") for _, _, body in handler.seen] == [None]


def test_a_node_that_answers_a_stage_with_no_http_never_fails_the_update(tmp_path):
    """Review round 1 (M1): the node may be hostile — a status line
    http.client cannot parse is no OSError, and a stage it garbles is lost,
    never raised into the update."""
    import socket
    import threading
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)

    def garble():
        conn, _ = server.accept()
        conn.recv(65536)
        conn.sendall(b"NOT-HTTP garbage\r\n\r\n")
        conn.close()
    threading.Thread(target=garble, daemon=True).start()
    try:
        assert ha.tell_stage("stop", None, KEY.encode(), f"http://127.0.0.1:{server.getsockname()[1]}",
                             tmp_path) is False
    finally:
        server.close()


@pytest.mark.parametrize("fail_at", ["copy", "move"])
def test_a_failure_after_the_stop_always_ends_on_the_way_back_with_the_node_started(checkout, monkeypatch, fail_at):
    up = _Update(checkout, monkeypatch, fail_at=fail_at)
    state = {}
    outcome, detail, release, _ = ha.verb_update(state, 1000.0, checkout)
    assert outcome in ("undone", "failed") and "could not be put in place" in detail
    # the way back stops the node again first, then puts each thing back
    assert up.calls[up.calls.index("stop"):] == (["stop", "copy", "stop"] if fail_at == "copy"
                                                 else ["stop", "copy", "move", "stop", "back", "databases", "restore"])
    assert up.started, "the way back ends with the node started"
    assert "moving" not in state and state["update_failed"]["commit"] == "c" * 40
    assert ha.read_env(checkout / ".env")["SAUTIUM_BACKEND_IMAGE"] == "sautium-backend:v0.2.0-old"


def test_a_release_whose_agent_does_not_start_is_taken_back(checkout, monkeypatch):
    up = _Update(checkout, monkeypatch, body_ok=False)
    state = {}
    outcome, detail, _, _ = ha.verb_update(state, 1000.0, checkout)
    assert outcome == "undone" and "host agent does not start" in detail
    assert "restore" in up.calls and "back" in up.calls


def test_a_release_that_did_not_start_is_not_tried_again_for_a_day(checkout, monkeypatch):
    up = _Update(checkout, monkeypatch, healthy=(False, True))
    state = {}
    assert ha.verb_update(state, 1000.0, checkout)[0] == "undone"
    up.calls.clear()
    assert ha.verb_update(state, 1001.0, checkout)[0] == "floor"
    # no build, no stop, nothing dropped, the running database not asked to start: the forged loop costs two
    # questions of the database
    assert up.calls == ["room"]
    up.healthy = [True]
    assert ha.verb_update(state, 1000.0 + ha.UPDATE_NOOP_FLOOR, checkout)[0] == "updated"


def test_an_update_pulls_the_image_its_release_names_and_builds_nothing(checkout, monkeypatch):
    up = _Update(checkout, monkeypatch, images=_image_list(), served=[NAMED])
    state = {}
    outcome, detail, release, _ = ha.verb_update(state, 1000.0, checkout)
    assert (outcome, release) == ("updated", "v0.3.0")
    # the database's room and the survey first; the image's room and the copy's together; the pull by
    # digest; the copy's room once more with the image here; and only then the name every later step uses
    assert up.calls == ["room", "status", "room", f"pull {REGISTRY}", "room", "clear",
                        f"tag {REGISTRY} sautium-backend:v0.3.0-cccccccccccc", "stop", "copy", "move"]
    assert state["installed"]["reference"] == NAMED and "update_failed" not in state
    assert ha.read_env(checkout / ".env")["SAUTIUM_BACKEND_IMAGE"] == "sautium-backend:v0.3.0-cccccccccccc"


def test_a_list_that_names_each_images_sources_is_pulled_as_one_that_does_not(checkout, monkeypatch):
    """The sources published beside each image (the package list, the GPL
    and LGPL packages' sources) are the release's to check: format 1 gains
    the key, and the agent pulls the image the list names, never them."""
    entry = json.loads(_image_list())["images"]["m1-a1-s1"]
    up = _Update(checkout, monkeypatch, served=[NAMED], images=_image_list(
        images={"m1-a1-s1": {**entry, "sources": "sha256:" + "5e" * 32}}))
    assert ha.verb_update({}, 1000.0, checkout)[0] == "updated"
    assert [call for call in up.calls if call.startswith(("pull", "tag"))] == [
        f"pull {REGISTRY}", f"tag {REGISTRY} sautium-backend:v0.3.0-cccccccccccc"]


def test_a_release_on_an_image_this_machine_has_downloads_nothing(checkout, monkeypatch, capfd):
    up = _Update(checkout, monkeypatch, images=_image_list(), here=[NAMED], docker_free=0)   # no room is needed
    assert ha.verb_update({}, 1000.0, checkout)[0] == "updated"
    assert not [call for call in up.calls if call.startswith(("pull", "build"))]
    assert f"tag {REGISTRY} sautium-backend:v0.3.0-cccccccccccc" in up.calls
    assert "nothing to download" in capfd.readouterr().err


def test_the_next_registry_serves_the_image_when_the_first_does_not(checkout, monkeypatch):
    up = _Update(checkout, monkeypatch, images=_image_list(), served=[NAMED_AT_MIRROR])
    state = {}
    assert ha.verb_update(state, 1000.0, checkout)[0] == "updated"
    assert [call for call in up.calls if call.startswith(("pull", "tag", "build"))] == [
        f"pull {REGISTRY}", f"pull {MIRROR}", f"tag {MIRROR} sautium-backend:v0.3.0-cccccccccccc"]
    assert state["installed"]["reference"] == NAMED_AT_MIRROR


@pytest.mark.parametrize("wrong, why", [
    (json.dumps([{"RepoDigests": [f"{REGISTRY}@sha256:{'ef' * 32}"], "Config": {"Labels": {}}}]),
     "does not carry the digest the release names"),
    (json.dumps([{"RepoDigests": [NAMED], "Config": {"Labels": {"org.sautium.runtime": "0" * 64,
                                                                "org.sautium.variant": "m1-a1-s1"}}}]),
     "another runtime or variant"),
])
def test_an_image_that_is_not_the_one_the_release_names_is_never_run(checkout, monkeypatch, capfd, wrong, why):
    """A registry is asked for bytes and never believed about them: an image
    that arrives without the named digest is removed, and the update builds."""
    up = _Update(checkout, monkeypatch, images=_image_list(registries=[REGISTRY]), served=[NAMED],
                 wrong={NAMED: wrong})
    assert ha.verb_update({}, 1000.0, checkout)[0] == "updated"
    assert f"rm {NAMED}" in up.calls and "build" in up.calls
    assert not [call for call in up.calls if call.startswith("tag")]
    said = capfd.readouterr().err
    assert why in said and "building sautium-backend:v0.3.0-cccccccccccc" in said


@pytest.mark.parametrize("images, why, pulls", [
    (None, "names no images", 0),
    (_image_list(runtime="0" * 64), "built for other inputs", 0),
    (_image_list(images={}), "no image for this install (m1-a1-s1)", 0),
    (_image_list(format=2), "format this version does not read", 0),
    (_image_list(), "no such host", 2),
], ids=["no list", "another key", "no variant", "another format", "no registry answers"])
def test_whatever_stops_the_pull_ends_in_the_build_on_a_machine_that_can_build(checkout, monkeypatch, capfd, images,
                                                                              why, pulls):
    up = _Update(checkout, monkeypatch, images=images, fail_at="build")
    state = {}
    with pytest.raises(ha.Refusal, match="did not build"):
        ha.verb_update(state, 1000.0, checkout)
    assert len([call for call in up.calls if call.startswith("pull")]) == pulls
    # the day's try is the build's, written as it starts — never a pull's
    assert state["update_failed"] == {"commit": "c" * 40, "at": 1000.0}
    assert why in capfd.readouterr().err


def test_a_board_that_cannot_build_takes_the_release_it_can_download(checkout, monkeypatch):
    """Compiling the image's Python takes about 1 GB at once, so a 2 GB board
    cannot build — and is refused only where it can also not pull."""
    up = _Update(checkout, monkeypatch, ram_gib=1.8, images=_image_list(), served=[NAMED])
    assert ha.verb_update({}, 1000.0, checkout)[0] == "updated"
    assert "build" not in up.calls


def test_a_board_that_cannot_build_is_refused_when_no_registry_answers_and_that_is_not_the_days_try(
        checkout, monkeypatch):
    up = _Update(checkout, monkeypatch, ram_gib=1.8, images=_image_list())
    state = {}
    outcome, detail, release, _ = ha.verb_update(state, 1000.0, checkout)
    assert (outcome, release) == ("refused", "v0.3.0")
    assert "could not be downloaded" in detail and "no such host" in detail and "nothing moved" in detail
    assert "1.8 GB of memory" in detail and "needs 2.5 GB" in detail
    # never a build that ends in the out-of-memory killer, nothing stopped, nothing dropped
    assert not [call for call in up.calls if call in ("build", "stop", "clear", "copy")]
    assert "update_failed" not in state and "moving" not in state
    up.calls.clear()
    # asked again within minutes: a floor, with no fetch and no pull
    assert ha.verb_update(state, 1001.0, checkout)[0] == "floor" and up.calls == []
    # and after it the registry answers
    up.served.add(NAMED)
    assert ha.verb_update(state, 1000.0 + ha.HELD_FLOOR, checkout)[0] == "updated"
    assert "update_unpulled_at" not in state


@pytest.mark.parametrize("images", [None, _image_list(images={}), _image_list(runtime="0" * 64)],
                         ids=["no list", "no variant", "another key"])
def test_a_board_that_cannot_build_waits_for_a_release_that_names_its_image(checkout, monkeypatch, images):
    up = _Update(checkout, monkeypatch, ram_gib=1.8, images=images)
    state = {}
    outcome, detail, release, _ = ha.verb_update(state, 1000.0, checkout)
    assert (outcome, release) == ("refused", "v0.3.0")
    assert "has no ready image for this install" in detail and "takes the next release that has one" in detail
    assert "1.8 GB of memory" in detail
    assert not [call for call in up.calls if call.startswith(("pull", "build", "stop"))]
    # nothing is remembered: the next release is asked for as soon as it is there
    assert state == {"check_at": 1000.0}
    up = _Update(checkout, monkeypatch, ram_gib=2.8, images=images)          # a 3 GB machine's MemTotal builds
    assert ha.verb_update({}, 1000.0, checkout)[0] == "updated" and "build" in up.calls


def test_a_disk_with_no_room_for_the_image_is_said_before_anything_is_pulled(checkout, monkeypatch):
    up = _Update(checkout, monkeypatch, images=_image_list(), served=[NAMED], docker_free=2 << 30)
    state = {}
    outcome, detail, _, _ = ha.verb_update(state, 1000.0, checkout)
    # the image and the database's copy sized together: one disk holds both
    assert outcome == "refused" and re.search(r"the release's image and the database's copy need \d+\.\d GB free "
                                              r"where Docker keeps its images, and 2\.1 GB is", detail), detail
    assert "Nothing moved" in detail
    # no pull, and no build either (it would need more); not the day's try
    assert not [call for call in up.calls if call.startswith(("pull", "build", "stop"))]
    assert "update_failed" not in state and "update_unpulled_at" not in state
    # room for the image alone, not for the image and the copy: still refused before the pull — the sum
    # is asked, the database's size in it (10 GiB here: 12.9 GB of the copy beside ~7 GB of the image)
    up = _Update(checkout, monkeypatch, images=_image_list(), served=[NAMED], docker_free=int(12e9))
    outcome, detail, _, _ = ha.verb_update({}, 1000.0, checkout)
    assert outcome == "refused" and "the database's copy need" in detail
    assert not [call for call in up.calls if call.startswith("pull")]
    # what an earlier update left beside the database counts as room: it is dropped before the copy
    up = _Update(checkout, monkeypatch, images=_image_list(), served=[NAMED], docker_free=int(12e9), left=8 << 30)
    assert ha.verb_update({}, 1000.0, checkout)[0] == "updated"


def test_an_image_whose_download_took_the_copys_room_is_removed_again(checkout, monkeypatch):
    """One disk holds Docker's images and the database: each fits alone,
    not both. Left there, the image would refuse every later request at the
    first question — before the agent could say what took the room."""
    up = _Update(checkout, monkeypatch, images=_image_list(), served=[NAMED], free=(20 << 30, 20 << 30, 2 << 30))
    state = {}
    with pytest.raises(ha.Refusal) as refused:
        ha.verb_update(state, 1000.0, checkout)
    assert (refused.value.outcome, refused.value.release) == ("refused", "v0.3.0")
    assert "no room for its copy" in refused.value.detail and "the image was removed again" in refused.value.detail
    assert up.calls == ["room", "status", "room", f"pull {REGISTRY}", "room", f"rm {NAMED}"]
    # no name was given to it, nothing is remembered, nothing stopped; not the day's try — and not a
    # download at every asking either
    assert state == {"check_at": 1000.0, "pulled": [], "update_unpulled_at": 1000.0} and NAMED not in up.here
    up.calls.clear()
    assert ha.verb_update(state, 1001.0, checkout)[0] == "floor" and up.calls == []
    # the room made: the same request goes through
    up = _Update(checkout, monkeypatch, images=_image_list(), served=[NAMED])
    assert ha.verb_update(state, 1000.0 + ha.HELD_FLOOR, checkout)[0] == "updated"
    # the image a kept release runs on is never the one removed
    up = _Update(checkout, monkeypatch, images=_image_list(), here=[NAMED], free=(20 << 30, 2 << 30))
    running = {"installed": {"name": "v0.2.0", "image": "sautium-backend:v0.2.0-old", "reference": NAMED}}
    with pytest.raises(ha.Refusal, match="no room for its copy"):
        ha.verb_update(running, 1000.0, checkout)
    assert f"rm {NAMED}" not in up.calls and NAMED in up.here


def test_an_image_built_here_that_took_the_copys_room_loses_its_name(checkout, monkeypatch):
    tag = "sautium-backend:v0.3.0-cccccccccccc"

    def docker_with(up, rm_code):
        """The harness, with the built image there until its `rm` succeeds."""
        removed, answer = [], up.run

        def run(args, **kw):
            if args[:3] == ["docker", "image", "rm"]:
                removed.append((args[3], rm_code))
                return subprocess.CompletedProcess(args, rm_code, b"", b"")
            if args[:3] == ["docker", "image", "inspect"] and args[-1] == tag:
                gone = (tag, 0) in removed
                return subprocess.CompletedProcess(args, 1 if gone else 0, b"" if gone else b"sha256:abc\n",
                                                   b"Error response from daemon: No such image: x\n" if gone else b"")
            return answer(args, **kw)
        monkeypatch.setattr(ha, "_run", run)
        return removed

    up = _Update(checkout, monkeypatch, free=(20 << 30, 2 << 30))
    removed = docker_with(up, 0)
    with pytest.raises(ha.Refusal) as refused:
        ha.verb_update({}, 1000.0, checkout)
    assert "the image built for v0.3.0 was removed again" in refused.value.detail
    assert removed == [(tag, 0)] and "stop" not in up.calls
    # a removal that did not happen is not said to have
    up = _Update(checkout, monkeypatch, free=(20 << 30, 2 << 30))
    docker_with(up, 1)
    with pytest.raises(ha.Refusal) as refused:
        ha.verb_update({}, 1000.0, checkout)
    assert "the image built for v0.3.0 stays under its name" in refused.value.detail


@pytest.mark.parametrize("answer, remembered", [
    ((1, b"Error response from daemon: No such image: x\n"), False),
    ((1, b"failed to connect to the docker API at unix:///var/run/docker.sock\n"), True),
    ((1, b"permission denied while trying to connect to the docker API\n"), True),
    ("no answer in time", True),
], ids=["no such image", "the daemon is restarting", "denied", "no answer in time"])
def test_an_image_is_forgotten_only_on_dockers_own_word_that_it_is_gone(checkout, monkeypatch, answer, remembered):
    """Docker's exit code is the same 1 for "no such image" and for a daemon
    it cannot reach: an image taken for gone while it is still on the disk
    would never be named again — by a later update or by a removal."""
    left = f"{REGISTRY}@sha256:{'07' * 32}"
    up = _Update(checkout, monkeypatch, images=_image_list(), here=[left], free=(2 << 30,))
    harness = up.run

    def run(args, **kw):
        if args[:3] == ["docker", "image", "rm"]:
            return subprocess.CompletedProcess(args, 0, b"", b"")
        if args[:3] == ["docker", "image", "inspect"] and args[-1] == left:
            if answer == "no answer in time":
                raise subprocess.TimeoutExpired(args, kw.get("timeout"))
            return subprocess.CompletedProcess(args, answer[0], b"", answer[1])
        return harness(args, **kw)
    monkeypatch.setattr(ha, "_run", run)
    state = {"pulled": [left]}
    with pytest.raises(ha.Refusal, match="no room for its copy"):
        ha.verb_update(state, 1000.0, checkout)
    assert (left in state["pulled"]) is remembered


@pytest.mark.parametrize("answer, removes", [
    ((1, b"failed to connect to the docker API at unix:///var/run/docker.sock\n"), False),
    ("no answer in time", False),
    ((1, b"Error response from daemon: No such image: sautium-backend:v0.2.0-old\n"), True),
], ids=["the daemon is restarting", "no answer in time", "the node's image is not there"])
def test_nothing_is_removed_while_docker_does_not_say_what_the_running_image_names(checkout, monkeypatch, answer,
                                                                                   removes):
    """What the node runs on is read from Docker before anything is removed.
    A list read short — Docker not answering — would let the running
    image's digest be taken for an unused one."""
    left = f"{REGISTRY}@sha256:{'07' * 32}"
    up = _Update(checkout, monkeypatch, images=_image_list(), here=[left], free=(2 << 30,))
    harness = up.run

    def run(args, **kw):
        if args[:3] == ["docker", "image", "inspect"] and args[-1] == "sautium-backend:v0.2.0-old":
            if answer == "no answer in time":
                raise subprocess.TimeoutExpired(args, kw.get("timeout"))
            return subprocess.CompletedProcess(args, answer[0], b"", answer[1])
        return harness(args, **kw)
    monkeypatch.setattr(ha, "_run", run)
    state = {"pulled": [left]}
    with pytest.raises(ha.Refusal, match="no room for its copy"):
        ha.verb_update(state, 1000.0, checkout)
    assert (f"rm {left}" in up.calls) is removes and (left not in state["pulled"]) is removes


def test_an_image_an_unfinished_update_left_is_removed_when_it_takes_the_copys_room(checkout, monkeypatch):
    """An update killed between its pull and its move leaves the image with
    nothing to undo. On a disk the database shares it would refuse every
    later request at the first question."""
    left = f"{REGISTRY}@sha256:{'07' * 32}"
    up = _Update(checkout, monkeypatch, images=_image_list(), served=[NAMED], here=[left],
                 free=(2 << 30, 20 << 30))
    state = {"pulled": [left]}
    assert ha.verb_update(state, 1000.0, checkout)[0] == "updated"
    assert up.calls[:3] == ["room", f"rm {left}", "room"] and left not in up.here
    # with nothing of its own to remove, the refusal stands
    up = _Update(checkout, monkeypatch, images=_image_list(), served=[NAMED], free=(2 << 30,))
    with pytest.raises(ha.Refusal, match="no room for its copy"):
        ha.verb_update({}, 1000.0, checkout)
    assert up.calls == ["room"]
    # the image the node runs on is never one to remove, whoever named it: the setup pulls and names
    # an image and leaves no record of it with the agent
    up = _Update(checkout, monkeypatch, images=_image_list(), here=[left], free=(2 << 30,))
    answer = up.run
    monkeypatch.setattr(ha, "_run", lambda args, **kw: subprocess.CompletedProcess(
        args, 0, json.dumps([left]).encode(), b"") if args[-1] == "sautium-backend:v0.2.0-old" else answer(args, **kw))
    state = {"pulled": [left]}
    with pytest.raises(ha.Refusal, match="no room for its copy"):
        ha.verb_update(state, 1000.0, checkout)
    assert f"rm {left}" not in up.calls and state["pulled"] == [left]
    # an image that could not be removed stays remembered
    up = _Update(checkout, monkeypatch, images=_image_list(), here=[left], free=(2 << 30,))
    answer = up.run
    monkeypatch.setattr(ha, "_run", lambda args, **kw: subprocess.CompletedProcess(args, 1, b"", b"in use")
                        if args[:3] == ["docker", "image", "rm"] else answer(args, **kw))
    state = {"pulled": [left]}
    with pytest.raises(ha.Refusal, match="no room for its copy"):
        ha.verb_update(state, 1000.0, checkout)
    assert state["pulled"] == [left]


def test_a_removal_that_fails_after_a_kept_update_is_not_the_updates_failure(checkout, monkeypatch):
    before_last = f"{REGISTRY}@sha256:{'01' * 32}"
    up = _Update(checkout, monkeypatch, images=_image_list(), served=[NAMED])
    answer = up.run

    def slow(args, **kw):
        if args[:3] == ["docker", "image", "rm"]:
            raise subprocess.TimeoutExpired(args, kw.get("timeout"))
        return answer(args, **kw)
    monkeypatch.setattr(ha, "_run", slow)
    state = {"installed": {"name": "v0.2.0", "image": "sautium-backend:v0.2.0-old", "reference": None,
                           "previous": "sautium-backend:v0.1.9-older", "previous_reference": before_last}}
    assert ha.verb_update(state, 1000.0, checkout)[0] == "updated"
    assert state["installed"]["name"] == "v0.3.0"


def test_a_built_image_says_what_it_carries_and_is_built_by_buildkit(checkout, monkeypatch):
    up = _Update(checkout, monkeypatch)
    seen = []
    answer = up.run

    def run(args, **kw):
        if args[:2] == ["docker", "build"]:
            seen.append((args, kw.get("env") or {}))
        return answer(args, **kw)
    monkeypatch.setattr(ha, "_run", run)
    (checkout / ".env").write_text("SAUTIUM_IMAGE_MODELS=0\nSAUTIUM_IMAGE_ASSISTANT_CLI=0\nSAUTIUM_IMAGE_STREAMING=0\n")
    assert ha.verb_update({}, 1000.0, checkout)[0] == "updated"
    (args, env), = seen
    assert args[args.index("--label") + 1] == "org.sautium.variant=m0-a0-s0"
    assert env["DOCKER_BUILDKIT"] == "1"              # COPY --link is BuildKit's: the old builder is never fallen to


def test_the_selftest_loads_what_the_next_update_reads_a_releases_images_with(checkout, monkeypatch):
    monkeypatch.setenv("SAUTIUM_HOST_STARTER_API", "1")
    assert ha.selftest(checkout) == 0
    monkeypatch.setattr(ha, "release_images", lambda: (_ for _ in ()).throw(SyntaxError("a newer python's")))
    with pytest.raises(SyntaxError):
        ha.selftest(checkout)


def test_the_image_before_last_goes_by_its_digest_too_unless_a_kept_release_runs_on_it(checkout, monkeypatch):
    """An image pulled by digest is not gone when its tag is."""
    before_last, last = f"{REGISTRY}@sha256:{'01' * 32}", f"{REGISTRY}@sha256:{'02' * 32}"
    up = _Update(checkout, monkeypatch, images=_image_list(), served=[NAMED])
    state = {"installed": {"name": "v0.2.0", "image": "sautium-backend:v0.2.0-old", "reference": last,
                           "previous": "sautium-backend:v0.1.9-older", "previous_reference": before_last}}
    assert ha.verb_update(state, 1000.0, checkout)[0] == "updated"
    assert f"rm {before_last}" in up.calls and f"rm {last}" not in up.calls
    assert (state["installed"]["reference"], state["installed"]["previous_reference"]) == (NAMED, last)
    # three releases on one image: its digest is never removed from under the running node
    up = _Update(checkout, monkeypatch, images=_image_list(), here=[NAMED])
    state = {"installed": {"name": "v0.2.0", "image": "sautium-backend:v0.2.0-old", "reference": NAMED,
                           "previous": "sautium-backend:v0.1.9-older", "previous_reference": NAMED}}
    assert ha.verb_update(state, 1000.0, checkout)[0] == "updated"
    assert not [call for call in up.calls if call.startswith("rm sha") or call == f"rm {NAMED}"]


def test_the_way_back_from_a_pulled_release_pulls_nothing(checkout, monkeypatch):
    up = _Update(checkout, monkeypatch, images=_image_list(), served=[NAMED], fail_at="move")
    state = {}
    assert ha.verb_update(state, 1000.0, checkout)[0] in ("undone", "failed")
    assert len([call for call in up.calls if call.startswith("pull")]) == 1
    assert up.calls.index(f"pull {REGISTRY}") < up.calls.index("stop") < up.calls.index("back")
    assert ha.read_env(checkout / ".env")["SAUTIUM_BACKEND_IMAGE"] == "sautium-backend:v0.2.0-old"
    assert state["update_failed"]["commit"] == "c" * 40          # a release that did not start: the day's
    # its image stays for the next try, remembered: a later release that starts removes it
    assert state["pulled"] == [NAMED] and NAMED in up.here
    later, digest = f"{REGISTRY}@sha256:{'aa' * 32}", "sha256:" + "aa" * 32
    up = _Update(checkout, monkeypatch, served=[later], images=_image_list(images={"m1-a1-s1": {
        "digest": digest, "bytes": {"amd64": 5, "arm64": 5}}}))
    assert ha.verb_update(state, 1000.0 + ha.UPDATE_NOOP_FLOOR, checkout)[0] == "updated"
    assert f"rm {NAMED}" in up.calls and f"rm {later}" not in up.calls and "pulled" not in state


def test_an_update_a_run_did_not_finish_is_undone_at_the_next_start(checkout, node, monkeypatch):
    handler, api = node
    up = _Update(checkout, monkeypatch)
    monkeypatch.setenv("SAUTIUM_HOST_STARTER_API", "1")
    ha.save_state({"moving": {"from": "a" * 40, "image": "sautium-backend:v0.2.0-old", "to": "c" * 40,
                              "name": "v0.3.0", "tag": "sautium-backend:v0.3.0-cccccccccccc",
                              "copy": "music_ai_pre_update"}}, checkout)
    ha.set_env(checkout / ".env", "SAUTIUM_BACKEND_IMAGE", "sautium-backend:v0.3.0-cccccccccccc")
    up.at = "c" * 40
    assert ha.run(checkout, api, now=50.0, verbs={}, start_probe=lambda: None) == 0
    said = json.loads(handler.seen[0][2])
    assert (said["verb"], said["outcome"]) == ("update", "undone") and "did not finish" in said["detail"]
    assert "back" in up.calls and "restore" in up.calls
    assert "moving" not in ha.load_state(checkout)
    assert ha.read_env(checkout / ".env")["SAUTIUM_BACKEND_IMAGE"] == "sautium-backend:v0.2.0-old"


def test_files_git_does_not_know_among_the_code_stop_the_update(tmp_path):
    root = tmp_path / "co"
    (root / "backend" / "routers").mkdir(parents=True)
    (root / "mcp").mkdir()
    (root / "backend" / "main.py").write_text("x = 1\n")
    (root / ".gitignore").write_text("backend/data/\n__pycache__/\n*.pyc\n**/.env\n")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"],
                   check=True)
    (root / "backend" / "data").mkdir()
    (root / "backend" / "data" / ".node_key").write_text("k")
    (root / "backend" / "__pycache__").mkdir()
    (root / "backend" / "__pycache__" / "main.cpython-311.pyc").write_bytes(b"x")
    assert ha.leftovers(root) == []
    (root / "backend" / ".env").write_text("POSTGRES_HOST=elsewhere\n")
    (root / "backend" / "json.py").write_text("print('shadow')\n")
    (root / "backend" / "routers" / "sync.pyc").write_bytes(b"x")
    (root / "mcp" / "extra.py").write_text("x")
    assert sorted(ha.leftovers(root)) == ["backend/.env", "backend/json.py", "backend/routers/sync.pyc",
                                          "mcp/extra.py"]


def test_uninstall_takes_the_key_so_the_node_learns_it_has_no_agent(checkout, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    ha.uninstall(checkout, systemctl=lambda *a: None)
    assert not (checkout / "host" / "agent.env").exists()


def test_the_agent_runs_at_the_user_managers_start_too_until_the_database_is_up():
    units = ha.units(Path("/srv/sautium"))
    boot = units[f"{ha.UNIT}-boot.service"]
    assert "[Install]\nWantedBy=default.target\n" in boot and "Restart=on-failure\n" in boot
    assert "StartLimitIntervalSec=0\n" in boot
    for name in (f"{ha.UNIT}.service", f"{ha.UNIT}-probe.service"):
        assert "[Install]" not in units[name] and "Restart=" not in units[name]


# Mount points inside a folder a container writes, as they stood before
# PI-NODE-2A: a node can leave a link where a NEW one would be, and the mount
# lands where the link points (over the code). None may be added.
NESTED_IN_WRITABLE = {"/app/data/tls", "/app/data/node_identity", "/app/data/mbdump", "/app/data/lbdump",
                      "/app/data/support", "/app/data/backup", "/app/data/export", "/app/data/seed",
                      "/app/data/atlas", "/home/agent/.claude/projects"}


@pytest.mark.parametrize("name", COMPOSE_FILES)
def test_no_new_mount_lands_inside_a_folder_the_node_writes(name):
    yaml = pytest.importorskip("yaml")
    mounts = _mounts(yaml.safe_load((REPO / name).read_text())["services"]["backend"])
    writable = [target for _, target, ro in mounts if not ro and target != "/app"]
    nested = {target for _, target, _ in mounts
              if any(target != w and target.startswith(w + "/") for w in writable)}
    assert nested <= NESTED_IN_WRITABLE, (name, nested - NESTED_IN_WRITABLE)


def test_an_update_builds_what_env_says_the_image_carries(checkout, monkeypatch):
    """The console setup records what it built without (the models, the
    assistant's CLI, the demo channel's runtime); an update that built the
    Dockerfile's defaults would put them back, gigabytes of them on a card."""
    up = _Update(checkout, monkeypatch)
    built = []
    real = up.run

    def run(args, **kw):
        if args[:2] == ["docker", "build"]:
            built.append(args)
        return real(args, **kw)

    monkeypatch.setattr(ha, "_run", run)
    with open(checkout / ".env", "a") as f:
        f.write("SAUTIUM_IMAGE_MODELS=0\nSAUTIUM_IMAGE_STREAMING=0\n")
    assert ha.verb_update({}, 1000.0, checkout)[0] == "updated"
    # and the image says what it carries (a choice .env does not hold is the Dockerfile's own: 1)
    assert built == [["docker", "build", "-f", "Dockerfile.mac", "--build-arg", "MODELS=0",
                      "--build-arg", "STREAMING=0", "--label", "org.sautium.variant=m0-a1-s0",
                      "-t", "sautium-backend:v0.3.0-cccccccccccc", "-"]]


def test_a_value_that_is_no_choice_stops_the_update_before_a_build(checkout, monkeypatch):
    up = _Update(checkout, monkeypatch)
    with open(checkout / ".env", "a") as f:
        f.write("SAUTIUM_IMAGE_MODELS=0 --network=host\n")
    state = {}
    outcome, detail, _, _ = ha.verb_update(state, 1000.0, checkout)
    assert outcome == "refused" and "SAUTIUM_IMAGE_MODELS in .env is neither 0 nor 1" in detail
    assert "build" not in up.calls and "update_failed" not in state


def test_the_image_arguments_are_the_dockerfiles_the_compose_files_and_the_agents():
    yaml = pytest.importorskip("yaml")
    dockerfile = (REPO / "backend" / ha.DOCKERFILE).read_text(encoding="utf-8")
    args = yaml.safe_load((REPO / ha.COMPOSE_FILE).read_text())["services"]["backend"]["build"]["args"]
    assert args == {arg: f"${{{key}:-1}}" for arg, key in ha.IMAGE_ARGS}
    for arg, _ in ha.IMAGE_ARGS:
        assert f"ARG {arg}=1\n" in dockerfile


def test_a_release_whose_image_did_not_build_is_not_built_again_for_a_day(checkout, monkeypatch):
    up = _Update(checkout, monkeypatch, fail_at="build")
    state = {}
    with pytest.raises(ha.Refusal, match="did not build"):
        ha.verb_update(state, 1000.0, checkout)
    assert "stop" not in up.calls
    up.calls.clear()
    assert ha.verb_update(state, 1001.0, checkout)[0] == "floor" and up.calls == ["room"]


# -- the cheap checks come before the build (MOVE-PREP-1, B-184) --

def test_a_stopped_nodes_update_starts_its_database_before_anything_is_built(checkout, monkeypatch):
    """On a 16 GB Pi a stopped node's update built for 24 minutes and then
    learnt that PostgreSQL was not running (MASTER-PI E0, F17). The update
    needs the database for its copy and ends with the node started: it
    brings the database up itself, before the survey and the build."""
    up = _Update(checkout, monkeypatch, database="stopped")
    surveyed = []
    survey = ha.survey
    monkeypatch.setattr(ha, "survey", lambda root=None: surveyed.append(list(up.calls)) or survey(root))
    state = {}
    assert ha.verb_update(state, 1000.0, checkout)[0] == "updated"
    assert up.calls == ["db-start", "room", "status", "build", "room", "clear", "stop", "copy", "move"]
    assert surveyed == [["db-start", "room"]]               # a refusal there would have cost no fetch
    assert "db-stop" not in up.calls                        # the update's end started the node whole


def test_a_database_that_does_not_start_refuses_before_the_build_and_is_no_days_try(checkout, monkeypatch):
    up = _Update(checkout, monkeypatch, database="down")
    surveyed = []
    survey = ha.survey
    monkeypatch.setattr(ha, "survey", lambda root=None: surveyed.append(1) or survey(root))
    state = {}
    with pytest.raises(ha.Refusal) as refused:
        ha.verb_update(state, 1000.0, checkout)
    assert refused.value.outcome == "refused" and "up -d postgres says why" in refused.value.detail
    assert "nothing was built" in refused.value.detail
    assert up.calls == ["db-start", "db-stop"] and surveyed == []      # put back as found; no fetch, no build
    assert state == {}                                      # not the day's try, no floor of any kind
    up.calls.clear()
    up.database = "stopped"                                 # the person put it right: the next run goes on at once
    assert ha.verb_update(state, 1001.0, checkout)[0] == "updated" and "build" in up.calls


def test_no_room_for_the_copy_refuses_before_the_build_and_is_no_days_try(checkout, monkeypatch):
    up = _Update(checkout, monkeypatch, free=(1 << 30,))
    state = {}
    with pytest.raises(ha.Refusal, match="no room for its copy") as refused:
        ha.verb_update(state, 1000.0, checkout)
    assert refused.value.outcome == "refused"
    assert up.calls == ["room"] and "update_failed" not in state
    up.calls.clear()
    up.free = [1 << 40]
    assert ha.verb_update(state, 1001.0, checkout)[0] == "updated"


def test_a_refusal_before_the_stop_leaves_a_stopped_nodes_database_as_it_was_found(checkout, monkeypatch):
    """A node stopped whole stays stopped whole when the update moves
    nothing: the database this run started is stopped again — after a
    refusal for room, a failed build, or a survey that offers nothing."""
    up = _Update(checkout, monkeypatch, database="stopped", free=(1 << 30,))
    with pytest.raises(ha.Refusal, match="no room"):
        ha.verb_update({}, 1000.0, checkout)
    assert up.calls == ["db-start", "room", "db-stop"]
    up = _Update(checkout, monkeypatch, database="stopped", fail_at="build")
    with pytest.raises(ha.Refusal, match="did not build"):
        ha.verb_update({}, 1000.0, checkout)
    assert up.calls[-2:] == ["build", "db-stop"]
    up = _Update(checkout, monkeypatch, database="stopped")
    monkeypatch.setattr(ha, "survey", lambda root=None: {"head": "a" * 40, "installed": None, "offered": None,
                                                        "rewrite": None, "refused": [], "fork": None})
    assert ha.verb_update({}, 1000.0, checkout)[0] == "current"
    assert up.calls == ["db-start", "room", "db-stop"]
    # a database that was up when the update came is never stopped by it
    up = _Update(checkout, monkeypatch, fail_at="build")
    with pytest.raises(ha.Refusal, match="did not build"):
        ha.verb_update({}, 1000.0, checkout)
    assert "db-stop" not in up.calls


def test_a_request_that_moves_nothing_drops_nothing_and_never_restarts_a_running_database(checkout, monkeypatch):
    """Review round 1. The database a failed release left is "kept until the
    next update": a request the day's floor then answers, or one that finds
    nothing newer, is not that update. And a plain `up` on a running
    database makes its container again where a line of .env had moved —
    under the node: the database is asked up with --no-recreate (the fake
    refuses any other asking), which waits for one still recovering."""
    up = _Update(checkout, monkeypatch, healthy=(False, True))
    state = {}
    assert ha.verb_update(state, 1000.0, checkout)[0] == "undone"       # leaves music_ai_failed_update beside it
    for answer, found in (("floor", None), ("current", {"head": "a" * 40, "installed": None, "offered": None,
                                                         "rewrite": None, "refused": [], "fork": None})):
        if found:
            monkeypatch.setattr(ha, "survey", lambda root=None: found)
        up.calls.clear()
        assert ha.verb_update(state, 1001.0, checkout)[0] == answer
        assert up.calls == ["room"]                         # no "clear"


def test_what_earlier_updates_left_counts_as_room_before_the_build_and_is_dropped_after_it(checkout, monkeypatch):
    up = _Update(checkout, monkeypatch, free=(1 << 30, 1 << 40), left=100 << 30)
    assert ha.verb_update({}, 1000.0, checkout)[0] == "updated"
    assert up.calls == ["room", "status", "build", "room", "clear", "stop", "copy", "move"]
    up = _Update(checkout, monkeypatch, free=(1 << 30,), left=1 << 30)      # too little even with it
    with pytest.raises(ha.Refusal, match="no room for its copy"):
        ha.verb_update({}, 1000.0, checkout)
    assert up.calls == ["room"]


def test_a_database_whose_state_cannot_be_read_is_never_taken_for_a_stopped_one(checkout, monkeypatch):
    """Taken for stopped, a running node's database would be stopped under
    it at the end of a request that moved nothing."""
    up = _Update(checkout, monkeypatch, database="unknown")
    state = {}
    with pytest.raises(ha.Refusal) as refused:
        ha.verb_update(state, 1000.0, checkout)
    assert refused.value.outcome == "failed" and up.calls == [] and state == {}


def test_the_room_is_asked_again_after_the_build_and_that_refusal_is_the_days_try(checkout, monkeypatch):
    """The image lands on the disk the copy needs: room that was there
    before the build may be gone after it. Nothing moved — and the build was
    paid, so the release waits a day like any other that did not start."""
    up = _Update(checkout, monkeypatch, free=(1 << 40, 1 << 30))
    state = {}
    with pytest.raises(ha.Refusal, match="no room for its copy"):
        ha.verb_update(state, 1000.0, checkout)
    # … and what the failed release left stays: the answer says nothing moved
    assert up.calls == ["room", "status", "build", "room"] and "moving" not in state
    assert state["update_failed"] == {"commit": "c" * 40, "at": 1000.0}
    up.calls.clear()
    with pytest.raises(ha.Refusal, match="no room for its copy"):       # said again while it lasts, with no build
        ha.verb_update(state, 1001.0, checkout)
    assert up.calls == ["room"]
    up.calls.clear()
    up.free = [1 << 40]
    assert ha.verb_update(state, 1002.0, checkout)[0] == "floor" and up.calls == ["room"]


def test_an_update_whose_run_died_after_a_good_start_is_kept_not_undone(checkout, node, monkeypatch):
    """The power went while the release was starting; Docker started it again
    at boot and it ran: the agent's next start keeps it (the checkout moved,
    .env names its image, it is up and its agent answers) — it never puts
    the old database over what the release has written since."""
    handler, api = node
    up = _Update(checkout, monkeypatch)
    monkeypatch.setenv("SAUTIUM_HOST_STARTER_API", "1")
    monkeypatch.setattr(ha, "git", lambda *a, **k: "c" * 40 if a[:2] == ("rev-parse", "--verify") else "")
    ha.set_env(checkout / ".env", "SAUTIUM_BACKEND_IMAGE", "sautium-backend:v0.3.0-cccccccccccc")
    ha.save_state({"moving": {"from": "a" * 40, "image": "sautium-backend:v0.2.0-old", "to": "c" * 40,
                              "name": "v0.3.0", "tag": "sautium-backend:v0.3.0-cccccccccccc",
                              "copy": "music_ai_pre_update"}}, checkout)
    assert ha.run(checkout, api, now=50.0, verbs={}, start_probe=lambda: None) == 0
    said = json.loads(handler.seen[0][2])
    assert (said["verb"], said["outcome"]) == ("update", "updated") and "finished" in said["detail"]
    assert "restore" not in up.calls and "back" not in up.calls
    state = ha.load_state(checkout)
    assert "moving" not in state and state["installed"]["commit"] == "c" * 40


# -- a checkout that was cut -----------------------------------------------------

@pytest.fixture
def cut(checkout, monkeypatch):
    """A real checkout at the release before, and the move to the next one cut
    in the middle: its lock, one new file, one changed file, HEAD unmoved."""
    for key, value in {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t",
                       "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}.items():
        monkeypatch.setenv(key, value)
    (checkout / ".gitignore").write_text("/host/\n/run/\n/.env\n")
    (checkout / "backend").mkdir()
    (checkout / "backend" / "main.py").write_text("before\n")
    ha.git("init", "-q", "-b", "main", root=checkout)
    ha.git("add", ".", root=checkout)
    ha.git("commit", "-qm", "before", root=checkout)
    old = ha.head(checkout)
    (checkout / "backend" / "main.py").write_text("after\n")
    (checkout / "backend" / "new.py").write_text("new\n")
    ha.git("add", ".", root=checkout)
    ha.git("commit", "-qm", "after", root=checkout)
    new = ha.head(checkout)
    ha.git("checkout", "-q", "--detach", old, root=checkout)
    (checkout / "backend" / "main.py").write_text("after\n")
    (checkout / "backend" / "new.py").write_text("ne")
    (checkout / ".git" / "index.lock").write_text("")
    return {"from": old, "to": new, "image": "i", "name": "v0.3.0", "tag": "i", "copy": None}


def _whole(checkout, commit):
    return ha.head(checkout) == commit and ha.git("status", "--porcelain", root=checkout) == "" \
        and ha.leftovers(checkout) == []


def test_a_move_that_was_cut_is_put_back_whole(checkout, cut):
    """git's lock refused the way back's own checkout, which was only noted:
    the node then ran the files of two releases, and refused every later
    update for "local changes" (until 2026-12-23)."""
    ha._put_back(checkout, cut)
    assert _whole(checkout, cut["from"]) and not (checkout / "backend" / "new.py").exists()
    ha._checkout(checkout, cut, cut["to"])
    assert _whole(checkout, cut["to"])


def test_a_lock_is_never_taken_from_a_git_that_still_runs(checkout, cut, monkeypatch):
    """One that outlived the agent that ran it writes the tree yet: nothing
    is touched, and the boot unit starts the agent again."""
    git = subprocess.Popen(["git", "cat-file", "--batch"], cwd=checkout, stdin=subprocess.PIPE)
    try:
        with pytest.raises(ha.Refusal, match=f"another git is at work in the checkout .PID {git.pid}."):
            ha._put_back(checkout, cut)
        monkeypatch.setattr(ha, "_database_up", lambda root: True)
        with pytest.raises(ha.NotReady, match="a git is still at work"):
            ha.resume({"moving": cut}, 50.0, checkout)
        assert (checkout / ".git" / "index.lock").exists()
    finally:
        git.stdin.close()
        git.wait(10)
    ha._put_back(checkout, cut)
    assert _whole(checkout, cut["from"])


def test_a_whole_checkout_is_put_back_beside_any_git(checkout, cut):
    """The release failed before its files were moved, and a person's own git
    is at work there: nothing is to be put back, and the node starts."""
    ha._put_back(checkout, cut)
    git = subprocess.Popen(["git", "cat-file", "--batch"], cwd=checkout, stdin=subprocess.PIPE)
    lock = checkout / ".git" / "index.lock"
    try:
        lock.write_text("")
        ha._put_back(checkout, cut)
        assert lock.exists()                                    # his, and left to him
        (checkout / "backend" / "new.py").write_text("ne")      # one file of the other release is enough
        with pytest.raises(ha.Refusal, match="another git is at work"):
            ha._put_back(checkout, cut)
    finally:
        git.stdin.close()
        git.wait(10)


def test_a_file_of_the_persons_where_the_release_puts_its_own_stops_the_update(checkout, monkeypatch):
    """git refuses such a move, and the way back takes the release's new files
    away: his is said before anything stops."""
    up = _Update(checkout, monkeypatch)
    (checkout / "notes.md").write_text("mine\n")
    monkeypatch.setattr(ha, "_moved_paths", lambda root, old, new, *options: [checkout / "notes.md"])
    outcome, detail, _, _ = ha.verb_update({}, 1000.0, checkout)
    assert outcome == "refused" and "where Sautium 0.3.0 puts its own: notes.md" in detail and "stop" not in up.calls


def test_nothing_starts_on_the_files_of_two_releases(checkout, monkeypatch):
    up = _Update(checkout, monkeypatch, fail_at="back", healthy=(False, True))
    state = {}
    outcome, detail, _, _ = ha.verb_update(state, 1000.0, checkout)
    assert outcome == "failed" and "the node is down: its files are of two releases" in detail
    assert "restore" not in up.calls and up.healthy == [True]          # started once: the release, never the mix
    up.fail_at = None
    outcome, detail, _, _ = ha.resume(state, 1001.0, checkout)          # the agent's next start, at once
    assert outcome == "undone" and "restore" in up.calls and "moving" not in state


def test_an_update_clears_a_left_lock_before_it_stops_the_node(checkout, monkeypatch):
    asked = []
    up = _Update(checkout, monkeypatch)
    monkeypatch.setattr(ha, "_free_checkout", lambda root: asked.append(list(up.calls)))
    assert ha.verb_update({}, 1000.0, checkout)[0] == "updated"
    assert asked and "stop" not in asked[0]

    def busy(root):
        raise ha.Refusal("refused", "another git is at work in the checkout (PID 7)")
    monkeypatch.setattr(ha, "_free_checkout", busy)
    up = _Update(checkout, monkeypatch)
    monkeypatch.setattr(ha, "_free_checkout", busy)
    outcome, detail, _, _ = ha.verb_update({}, 1000.0, checkout)
    assert outcome == "refused" and "another git" in detail and "stop" not in up.calls


def test_an_unfinished_update_waits_for_the_database_and_touches_nothing_before(checkout, node, monkeypatch):
    handler, api = node
    up = _Update(checkout, monkeypatch)
    monkeypatch.setenv("SAUTIUM_HOST_STARTER_API", "1")
    monkeypatch.setattr(ha, "_database_up", lambda root: False)
    moving = {"from": "a" * 40, "image": "sautium-backend:v0.2.0-old", "to": "c" * 40, "name": "v0.3.0",
              "tag": "sautium-backend:v0.3.0-cccccccccccc", "copy": "music_ai_pre_update"}
    ha.save_state({"moving": moving}, checkout)
    assert ha.run(checkout, api, now=50.0, verbs={}, start_probe=lambda: None) == 3     # the boot unit retries
    assert up.calls == [] and handler.seen == [] and ha.load_state(checkout)["moving"] == moving


def test_a_way_back_whose_database_did_not_go_back_is_tried_again(checkout, monkeypatch):
    up = _Update(checkout, monkeypatch, fail_at="restore", healthy=(False, True, True))
    state = {}
    outcome, detail, _, _ = ha.verb_update(state, 1000.0, checkout)
    assert outcome == "failed" and "put the database back" in detail
    assert state["moving"]["back_tried_at"] == 1000.0                      # kept: not the new schema forever
    assert ha.resume(state, 1000.0 + ha.RETRY_BACK - 1, checkout) is None
    up.fail_at = None
    outcome, detail, _, _ = ha.resume(state, 1000.0 + ha.RETRY_BACK, checkout)
    assert outcome == "undone" and "moving" not in state


def test_a_successful_update_is_saved_before_its_copy_is_dropped(checkout, monkeypatch):
    up = _Update(checkout, monkeypatch)
    seen = {}
    real = ha._psql

    def psql(root, env, *statements, **kw):
        if any(s.startswith("DROP DATABASE IF EXISTS \"music_ai_pre_update\"") for s in statements) and "copy" in up.calls:
            seen["saved"] = ha.load_state(checkout)
        return real(root, env, *statements, **kw)

    monkeypatch.setattr(ha, "_psql", psql)
    assert ha.verb_update({}, 1000.0, checkout)[0] == "updated"
    assert "moving" not in seen["saved"] and seen["saved"]["installed"]["commit"] == "c" * 40


def test_a_build_that_times_out_is_not_built_again_for_a_day(checkout, monkeypatch):
    up = _Update(checkout, monkeypatch)
    real = up.run

    def slow(args, **kw):
        if args[:2] == ["docker", "build"]:
            raise subprocess.TimeoutExpired(args, 3 * 3600)
        return real(args, **kw)

    monkeypatch.setattr(ha, "_run", slow)
    state = {}
    with pytest.raises(ha.Refusal, match="did not build"):
        ha.verb_update(state, 1000.0, checkout)
    assert ha.verb_update(state, 1001.0, checkout)[0] == "floor"


def test_a_refusal_for_the_checkouts_own_files_holds_for_minutes_not_a_day(checkout, monkeypatch):
    up = _Update(checkout, monkeypatch)
    monkeypatch.setattr(ha, "leftovers", lambda root=None: ["backend/.env"])
    state = {}
    assert ha.verb_update(state, 1000.0, checkout)[0] == "refused"
    assert ha.verb_update(state, 1001.0, checkout)[0] == "floor"
    monkeypatch.setattr(ha, "leftovers", lambda root=None: [])
    assert ha.verb_update(state, 1000.0 + ha.HELD_FLOOR, checkout)[0] == "updated"


def test_provider_packages_are_the_ones_the_person_named(tmp_path):
    root = tmp_path / "co"
    providers = root / "backend" / "streaming" / "providers"
    providers.mkdir(parents=True)
    (root / "mcp").mkdir()
    (root / ".gitignore").write_text("backend/streaming/providers/\n")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"],
                   check=True)
    (providers / "mine").mkdir()
    (providers / "planted").mkdir()
    (root / "host").mkdir()
    (root / "host" / "allowed-providers").write_text("# the person's\nmine\n")
    assert ha.leftovers(root) == ["backend/streaming/providers/planted"]
    (providers / "planted").rmdir()
    (providers / "mine").rmdir()
    (providers / "mine").symlink_to(tmp_path)
    assert ha.leftovers(root) == ["backend/streaming/providers/mine"]


def test_a_folder_with_more_entries_than_one_listing_is_left_not_a_crash(checkout, monkeypatch):
    monkeypatch.setattr(ha, "DRAIN_MAX", 4)
    deep = checkout / "run" / "requests" / "update"
    deep.mkdir()
    for i in range(10):
        (deep / f"x{i}").write_text("")
    asked, left = ha.drain(checkout)
    assert asked == ["update"] and left > 0


def test_env_lines_are_split_at_newlines_alone(tmp_path):
    env = tmp_path / ".env"
    env.write_bytes(b"A=1\r\nB=x\x0cy\nSAUTIUM_BACKEND_IMAGE=old\n")
    ha.set_env(env, "SAUTIUM_BACKEND_IMAGE", "new")
    assert env.read_bytes() == b"A=1\r\nB=x\x0cy\nSAUTIUM_BACKEND_IMAGE=new\n"


# -- .env: a key removed, and PostgreSQL's lines by the machine (PI-NODE-2C §7) --

def test_one_env_key_is_removed_and_every_other_line_kept(tmp_path):
    env = tmp_path / ".env"
    env.write_text("# PG_WORK_MEM=64MB was mine once\nPOSTGRES_PASSWORD=secret\nPG_WORK_MEM=4MB\n"
                   "MUSIC_LIBRARY_PATH='/srv/music'\n PG_WORK_MEM = 8MB\n")
    env.chmod(0o640)
    ha.unset_env(env, "PG_WORK_MEM")
    assert env.read_text() == ("# PG_WORK_MEM=64MB was mine once\nPOSTGRES_PASSWORD=secret\n"
                               "MUSIC_LIBRARY_PATH='/srv/music'\n")
    assert stat.S_IMODE(env.stat().st_mode) == 0o640
    assert "PG_WORK_MEM" not in ha.read_env(env)
    ha.unset_env(env, "NOT_THERE")
    assert env.read_text().count("\n") == 3
    assert [p.name for p in tmp_path.iterdir()] == [".env"]              # no file left beside it


SMALL_BOARD = ("POSTGRES_PASSWORD=secret\nPG_SHARED_BUFFERS=128MB\nPG_EFFECTIVE_CACHE_SIZE=512MB\n"
               "PG_MAINTENANCE_WORK_MEM=64MB\nPG_MAX_WAL_SIZE=512MB\nPG_WORK_MEM=4MB\nPG_MY_OWN=1\n")


def test_a_board_that_grew_loses_the_small_boards_lines(tmp_path):
    tier = ha.machine_tier()
    assert set(tier.pg_settings(1.8)) == set(tier.pg_settings(15.5)) == set(tier.PG_KEYS)
    env = tmp_path / ".env"
    env.write_text(SMALL_BOARD)
    changed, removed = ha.apply_env(env, tier.pg_settings(15.5))
    # the 16 GB board's one line: the shared memory its restore's index build takes (MOVE-PREP-1, B-188)
    assert changed == ["PG_SHM_SIZE"] and removed == [key for key in tier.PG_KEYS if key != "PG_SHM_SIZE"]
    # a hand's own line is not the table's
    assert env.read_text() == "POSTGRES_PASSWORD=secret\nPG_MY_OWN=1\nPG_SHM_SIZE=3gb\n"
    assert ha.apply_env(env, tier.pg_settings(15.5)) == ([], [])
    changed, removed = ha.apply_env(env, tier.pg_settings(3.7))
    assert removed == ["PG_SHM_SIZE"] and ha.read_env(env) == {
        "POSTGRES_PASSWORD": "secret", "PG_MY_OWN": "1", "PG_SHARED_BUFFERS": "256MB",
        "PG_EFFECTIVE_CACHE_SIZE": "1GB", "PG_MAINTENANCE_WORK_MEM": "128MB", "PG_MAX_WAL_SIZE": "1GB"}
    changed, removed = ha.apply_env(env, tier.pg_settings(1.8))             # and one that shrank
    assert "PG_WORK_MEM" in changed and ha.read_env(env)["PG_SHARED_BUFFERS"] == "128MB"


def test_the_agents_table_is_the_one_beside_its_body():
    tier = ha.machine_tier()
    assert Path(tier.__file__) == REPO / "desktop" / "machine_tier.py"
    compose = (REPO / ha.COMPOSE_FILE).read_text(encoding="utf-8")
    for key in tier.PG_KEYS:
        assert "${%s:-" % key in compose, key                              # every key is one the file reads


def test_an_update_sets_postgres_by_the_machines_memory_before_the_start(checkout, monkeypatch):
    up = _Update(checkout, monkeypatch, ram_gib=15.5)
    (checkout / ".env").write_text((checkout / ".env").read_text() + SMALL_BOARD)
    seen = {}
    healthy = ha._healthy
    monkeypatch.setattr(ha, "_healthy", lambda root: seen.update(ha.read_env(root / ".env")) or healthy(root))
    assert ha.verb_update({}, 1000.0, checkout)[0] == "updated"
    # the lines are there when compose starts the node: PostgreSQL is made again in the one `up`
    assert seen["SAUTIUM_BACKEND_IMAGE"] == "sautium-backend:v0.3.0-cccccccccccc"
    assert {key: seen[key] for key in seen if key in ha.machine_tier().PG_KEYS} == {"PG_SHM_SIZE": "3gb"}
    assert seen["PG_MY_OWN"] == "1"


def test_the_way_back_leaves_postgres_lines_as_the_machine_has_them(checkout, monkeypatch):
    _Update(checkout, monkeypatch, healthy=(False, True), ram_gib=3.7)
    assert ha.verb_update({}, 1000.0, checkout)[0] == "undone"
    env = ha.read_env(checkout / ".env")
    assert env["SAUTIUM_BACKEND_IMAGE"] == "sautium-backend:v0.2.0-old"     # the release's line went back
    assert env["PG_SHARED_BUFFERS"] == "256MB" and "PG_WORK_MEM" not in env  # the machine's stayed


def test_a_machine_whose_memory_cannot_be_read_keeps_its_lines(checkout, monkeypatch):
    up = _Update(checkout, monkeypatch)
    ha.machine_tier().machine_memory_kib = lambda: None
    (checkout / ".env").write_text((checkout / ".env").read_text() + SMALL_BOARD)
    assert ha.verb_update({}, 1000.0, checkout)[0] == "updated"
    assert ha.read_env(checkout / ".env")["PG_SHARED_BUFFERS"] == "128MB"


# -- the log an update loses (PI-NODE-2C §12.1) --------------------------------

LOG = b"".join(b"backend  | line %d\n" % n for n in range(200)) + b"backend  | setup code: K7QM-ZP4X\n"


def _logged(monkeypatch, text=LOG):
    def run(args, **kw):
        assert args[-5:] == ["logs", "--no-color", "--tail", "5000", "backend"] and not kw.get("check")
        return subprocess.CompletedProcess(args, 0, text, None)
    monkeypatch.setattr(ha, "_run", run)


def test_the_outgoing_log_is_kept_private_scrubbed_and_bounded(checkout, monkeypatch):
    _logged(monkeypatch)
    path = ha.keep_log(checkout, "update")
    assert path.parent == checkout / "host" / "logs" and ha.KEPT_NAME.fullmatch(path.name)
    assert path.name.endswith("-update.log")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    text = path.read_text()
    assert text.startswith("backend  | line 0\n") and "K7QM-ZP4X" not in text
    assert text.endswith("backend  | setup code: [setup code removed]\n") and ha.SETUP_CODE.search(text) is None
    assert [p.name for p in path.parent.iterdir()] == [path.name]         # no half-written file beside it
    # more than a mebibyte: its end, from a line's start
    _logged(monkeypatch, b"".join(b"backend  | %07d %s\n" % (n, b"x" * 80) for n in range(20000)))
    big = ha.take_log(checkout, "undo", now=86400.0)
    assert big.name == "backend-19700102-000000-undo.log"
    data = big.read_bytes()
    assert len(data) <= ha.KEPT_MAX and data.startswith(b"backend  | ") and data.endswith(b"0019999 " + b"x" * 80 + b"\n")


def test_the_three_newest_logs_are_kept_and_nothing_else_is_touched(checkout, monkeypatch):
    _logged(monkeypatch)
    logs = checkout / "host" / "logs"
    logs.mkdir()
    (logs / "notes.txt").write_text("the person's\n")
    (logs / "backend-20261122-101500-other.log").write_text("not one the agent names\n")
    for day, why in enumerate(("update", "undo", "setup", "update", "update"), start=1):
        assert ha.take_log(checkout, why, now=day * 86400.0)
    ha.trim_logs(checkout)
    assert [p.name for p in ha.kept_logs(checkout)] == [
        "backend-19700106-000000-update.log", "backend-19700105-000000-update.log",
        "backend-19700104-000000-setup.log"]
    assert sorted(p.name for p in logs.iterdir())[-2:] == ["backend-20261122-101500-other.log", "notes.txt"]
    ha.keep_log(checkout, "update")                                        # the verbs' way trims as it keeps
    assert len(ha.kept_logs(checkout)) == ha.KEPT_LOGS
    assert ha.kept_logs(checkout / "nowhere") == []


def test_a_log_that_cannot_be_kept_stops_nothing(checkout, monkeypatch, capfd):
    _logged(monkeypatch, b"")
    assert ha.keep_log(checkout, "update") is None                        # no container, no log: no empty file
    assert not (checkout / "host" / "logs").exists()

    def timeout(args, **kw):
        raise subprocess.TimeoutExpired(args, 120)
    monkeypatch.setattr(ha, "_run", timeout)
    assert ha.keep_log(checkout, "update") is None
    _logged(monkeypatch)
    (checkout / "host" / "logs").write_text("a file where the folder would be\n")
    assert ha.keep_log(checkout, "update") is None
    assert capfd.readouterr().err.count("the backend's log was not kept (update)") == 2
    assert ha.kept_logs(checkout) == []                                   # and a report still names none


def test_older_logs_that_cannot_be_trimmed_never_stop_what_keeps_the_new_one(checkout, monkeypatch):
    """The update and its way back call keep_log bare: an older file the
    agent cannot unlink must cost neither (PI-NODE-2C review round 1 — the
    way back stopped before its `rm`, the restore and the start)."""
    _logged(monkeypatch, b"INFO the release's last lines\n")

    def refuses(root=None):
        raise PermissionError(13, "Permission denied", "host/logs/backend-old.log")
    monkeypatch.setattr(ha, "trim_logs", refuses)
    path = ha.keep_log(checkout, "undo")
    assert path is not None and path.read_text() == "INFO the release's last lines\n"


def test_an_update_keeps_the_log_after_the_stop_and_before_the_container_goes(checkout, monkeypatch):
    up = _Update(checkout, monkeypatch, logs=LOG)
    assert ha.verb_update({}, 1000.0, checkout)[0] == "updated"
    assert up.calls == ["room", "status", "build", "room", "clear", "stop", "log", "copy", "move"]
    kept = ha.kept_logs(checkout)
    assert len(kept) == 1 and kept[0].name.endswith("-update.log") and "line 199" in kept[0].read_text()


def test_the_way_back_keeps_the_failed_releases_log_before_it_removes_its_container(checkout, monkeypatch):
    up = _Update(checkout, monkeypatch, logs=LOG, healthy=(False, True))
    assert ha.verb_update({}, 1000.0, checkout)[0] == "undone"
    assert up.calls == ["room", "status", "build", "room", "clear", "stop", "log", "copy", "move",
                        "stop", "back", "log", "rm", "databases", "restore"]
    assert {p.name.rsplit("-", 1)[1] for p in ha.kept_logs(checkout)} == {"update.log", "undo.log"}


def test_an_update_goes_on_when_its_log_cannot_be_kept(checkout, monkeypatch):
    up = _Update(checkout, monkeypatch, logs=LOG)
    (checkout / "host" / "logs").write_text("a file where the folder would be\n")
    assert ha.verb_update({}, 1000.0, checkout)[0] == "updated"
    assert up.calls == ["room", "status", "build", "room", "clear", "stop", "log", "copy", "move"]


def test_the_report_names_the_kept_logs_and_carries_the_newest_as_a_log(checkout, monkeypatch):
    def run(args, **kw):
        text = " ".join(args)
        out = (b"sautium-backend running (healthy)" if " ps " in f" {text} "
               else b"backend  | now\n" if text.endswith("--tail 2000 backend") else b"")
        return subprocess.CompletedProcess(args, 0, out, b"")
    monkeypatch.setattr(ha, "_run", run)
    report = json.loads(ha.verb_diagnostics({}, 1000.0, checkout)[3])["sections"]
    assert report["containers"] == "sautium-backend running (healthy)\nkept logs: none"
    assert "log: backend before the last update" not in report and report["log: backend"] == "backend  | now"

    logs = checkout / "host" / "logs"
    logs.mkdir()
    (logs / "backend-20261120-101500-update.log").write_text("older\n" * 2000)
    (logs / "backend-20261122-193000-undo.log").write_text("".join(f"line {n}\n" for n in range(3000)))
    report = json.loads(ha.verb_diagnostics({}, 2000.0, checkout)[3])["sections"]
    assert report["containers"].endswith(
        "\nkept logs: backend-20261122-193000-undo.log 28 KiB, backend-20261120-101500-update.log 11 KiB")
    kept = report["log: backend before the last update"].splitlines()
    assert kept[0] == "(host/logs/backend-20261122-193000-undo.log)"
    assert kept[1] == "line 1000" and kept[-1] == "line 2999" and len(kept) == ha.LOG_TAIL + 1
    # a log section on the node's side too: it rides a bundle only with the person's tick
    assert "log: backend before the last update" in ha.LOG_SECTIONS
    assert list(report)[list(report).index("log: backend") + 1] == "log: backend before the last update"


# -- the machine restarted or turned off (PI-POWER-1, B-361) ----------------------

def _busctl(answers: dict, calls: list = None):
    """busctl as logind answers: `answers` by method, JSON as busctl prints
    it; a method with no answer exits 1 (logind did not answer)."""
    def run(args, **kwargs):
        if args[0] == "loginctl":
            return subprocess.CompletedProcess(args, 0, answers.get("linger", b"yes\n"), b"")
        method = args[-1]
        if calls is not None:
            calls.append(method)
        if method not in answers:
            return subprocess.CompletedProcess(args, 1, b"", b"Failed to connect to bus")
        return subprocess.CompletedProcess(args, 0, json.dumps({"type": "s", "data": [answers[method]]}).encode(), b"")
    return run


def test_logind_is_asked_for_each_act_and_only_another_users_block_on_the_shutdown_counts(monkeypatch):
    me = os.getuid()
    inhibitors = [["shutdown:sleep", "unattended-upgrades", "Upgrading packages", "block", me + 1, 10],
                  ["shutdown", "NetworkManager", "a delay of its own", "delay", 0, 11],
                  ["sleep", "a player", "playing", "block", 0, 12],
                  ["shutdown", "my own desktop", "mine", "block", me, 13],
                  "not an inhibitor"]
    calls = []
    monkeypatch.setattr(ha, "_run", _busctl({"CanPowerOff": "yes", "CanReboot": "challenge",
                                             "ListInhibitors": inhibitors}, calls))
    assert ha.machine_power() == {"poweroff": "yes", "reboot": "challenge", "linger": True,
                                  "held": [{"who": "unattended-upgrades", "why": "Upgrading packages"}]}
    assert calls == ["CanPowerOff", "CanReboot", "ListInhibitors"]
    # logind gone, a word it never says, lingering off: nothing is taken for yes
    monkeypatch.setattr(ha, "_run", _busctl({"CanPowerOff": "maybe", "linger": b"no\n"}))
    assert ha.machine_power() == {"poweroff": None, "reboot": None, "linger": False, "held": []}


@pytest.mark.parametrize("machine, words", [
    ({"poweroff": "yes", "reboot": "yes", "linger": True, "held": []}, None),
    ({"poweroff": "yes", "reboot": "yes", "linger": False, "held": []},
     "after the machine's start Sautium would stay stopped until you sign in to it: let its services run while "
     "you are signed out — run cd {root} && ./sautium power"),
    ({"poweroff": "challenge", "reboot": "challenge", "linger": True, "held": []},
     "this machine does not let Sautium turn it off (logind answered challenge): run cd {root} && ./sautium power once"),
    ({"poweroff": None, "reboot": None, "linger": True, "held": []},
     "this machine does not let Sautium turn it off (logind answered nothing): run cd {root} && ./sautium power once"),
    ({"poweroff": "challenge", "reboot": "yes", "linger": True, "held": [{"who": "apt", "why": "upgrading"}]},
     "another program holds this machine's shutdown: apt (upgrading)"),
])
def test_what_refuses_the_machines_act_is_said_with_its_one_command(checkout, machine, words):
    said = ha.power_refusal("poweroff", machine, checkout)
    assert said == (words and words.format(root=checkout))


def test_neither_act_while_an_update_is_unfinished_nor_within_ten_minutes_of_the_machines_start(
        checkout, monkeypatch):
    """The floor is the machine's own uptime — a Pi with no clock battery may
    set its clock back at a boot — and holds both acts: the net under a
    request stuck or replayed at every start, which would otherwise loop a
    headless machine out of everyone's reach."""
    monkeypatch.setattr(ha, "machine_power", lambda: {"poweroff": "yes", "reboot": "yes", "linger": True, "held": []})
    monkeypatch.setattr(ha, "machine_up", lambda: 3600.0)
    assert ha.verb_reboot({"moving": {"name": "v0.4.0"}}, 1000.0, checkout)[0] == "refused"
    assert ha.verb_poweroff({"moving": {"name": "v0.4.0"}}, 1000.0, checkout)[0] == "refused"
    assert ha.verb_reboot({}, 1000.0, checkout) == ("done", "Sautium stops, then this machine restarts", None, None)
    monkeypatch.setattr(ha, "machine_up", lambda: ha.POWER_FLOOR - 1.0)
    assert ha.verb_poweroff({}, 1000.0, checkout) == (
        "floor", "this machine started 9 min ago: Sautium turns it off only 10 min after its start", None, None)
    assert ha.verb_reboot({}, 1000.0, checkout)[0] == "floor"


def test_the_machines_uptime_is_the_kernels(tmp_path, monkeypatch):
    uptime = tmp_path / "uptime"
    uptime.write_text("4242.17 16000.03\n")
    monkeypatch.setattr(ha, "UPTIME", uptime)
    assert ha.machine_up() == 4242.17


@pytest.fixture
def machine(checkout, monkeypatch):
    """The agent with the machine's every outside call recorded in one line:
    its answers to the node, Docker, logind's act."""
    monkeypatch.setenv("SAUTIUM_HOST_STARTER_API", "1")
    line = []
    monkeypatch.setattr(ha, "machine_power", lambda: {"poweroff": "yes", "reboot": "yes", "linger": True, "held": []})
    monkeypatch.setattr(ha, "boot_id", lambda: "boot-1")
    monkeypatch.setattr(ha, "machine_up", lambda: 3600.0)

    def answer(verb, outcome, detail, release, report, key, api, replayed=False, root=None, times=None):
        line.append(("answer", verb, outcome, detail))
        return True
    monkeypatch.setattr(ha, "answer", answer)
    monkeypatch.setattr(ha, "stop_backend", lambda root=None, check=True: line.append(("stop", "backend")))
    systemctl = {"code": 0}

    def run(args, **kwargs):
        line.append(tuple(args))
        return subprocess.CompletedProcess(args, systemctl["code"], b"", b"Call to PowerOff failed: Access denied")
    monkeypatch.setattr(ha, "_run", run)

    def compose(*args, **kwargs):
        if args[0] == "ps":
            return subprocess.CompletedProcess(args, 0, systemctl["database_exit"], b"")
        line.append(("compose", *args))
        return subprocess.CompletedProcess(args, 0, b"", b"")
    monkeypatch.setattr(ha, "compose", compose)
    systemctl["database_exit"] = b"0\n"
    return line, systemctl


def test_the_node_is_told_then_stopped_whole_and_only_then_the_machine_turned_off(checkout, machine):
    """The order the act rests on: the node hears the answer while it still
    listens (and stops what sounds before it takes it); the backend stops
    within its grace (its stop keeps the queue and its stop), then
    PostgreSQL by its fast shutdown within its own, its checkpoint written
    and its exit read; only then logind's act. Nothing more of the run."""
    line, _ = machine
    (checkout / "run" / "requests" / "poweroff").write_text("")
    assert ha.run(checkout, "http://127.0.0.1:9", now=50.0, start_probe=lambda: None) == 0
    assert line == [("answer", "poweroff", "done", "Sautium stops, then this machine turns off"),
                    ("stop", "backend"), ("compose", "kill", "-s", "SIGINT", "postgres"),
                    ("compose", "stop", "postgres"), ("systemctl", "--no-ask-password", "poweroff")]
    state = ha.load_state(checkout)
    assert state["parked"] == {"act": "poweroff", "at": 50.0, "boot": "boot-1"}
    assert "unsent" not in state


def test_a_database_that_did_not_stop_cleanly_leaves_the_machine_up_and_the_node_started(checkout, machine):
    """Its grace run out (a client held its smart shutdown, a stuck
    checkpoint) ends in Docker's kill: the crash recovery the act exists to
    spare — the machine is not powered, the node comes back, it is said."""
    line, systemctl = machine
    systemctl["database_exit"] = b"137\n"
    (checkout / "run" / "requests" / "poweroff").write_text("")
    assert ha.run(checkout, "http://127.0.0.1:9", now=50.0, start_probe=lambda: None) == 0
    assert not any(entry[0] == "systemctl" for entry in line)
    assert line[-1] == ("answer", "poweroff", "failed", "the database did not stop cleanly (exit 137): the machine "
                                                         "is left as it is. Sautium was started again.")
    assert "parked" not in ha.load_state(checkout)


def test_any_failure_past_the_nodes_stop_starts_it_again(checkout, machine, monkeypatch):
    """Parked in this boot, a node the run left stopped would stay down
    until the machine's next start (start_parked waits for another boot)."""
    line, _ = machine

    def broken(root=None, check=True):
        raise OSError("the stop's module did not load")
    monkeypatch.setattr(ha, "stop_backend", broken)
    (checkout / "run" / "requests" / "reboot").write_text("")
    assert ha.run(checkout, "http://127.0.0.1:9", now=50.0, start_probe=lambda: None) == 0
    assert line[1][:5] == ("compose", "up", "-d", "--no-build", "--no-recreate")
    assert line[2] == ("answer", "reboot", "failed", "OSError: the stop's module did not load. Sautium was started again.")
    assert "parked" not in ha.load_state(checkout)


def test_a_restart_logind_refused_starts_the_node_again_and_says_so(checkout, machine):
    line, systemctl = machine
    systemctl["code"] = 1
    (checkout / "run" / "requests" / "reboot").write_text("")
    assert ha.run(checkout, "http://127.0.0.1:9", now=50.0, start_probe=lambda: None) == 0
    assert line[:5] == [("answer", "reboot", "done", "Sautium stops, then this machine restarts"),
                        ("stop", "backend"), ("compose", "kill", "-s", "SIGINT", "postgres"),
                        ("compose", "stop", "postgres"), ("systemctl", "--no-ask-password", "reboot")]
    assert line[5][:5] == ("compose", "up", "-d", "--no-build", "--no-recreate")
    assert line[6] == ("answer", "reboot", "failed", "systemctl reboot said: Call to PowerOff failed: Access denied. "
                                                     "Sautium was started again.")
    state = ha.load_state(checkout)
    # not parked, and no failure of the body's (the right is the person's)
    assert "parked" not in state and "failed_since_installed" not in state


def test_an_act_asked_with_an_update_or_with_the_other_act(checkout, machine):
    line, _ = machine
    for name in ("reboot", "poweroff"):
        (checkout / "run" / "requests" / name).write_text("")
    assert ha.run(checkout, "http://127.0.0.1:9", now=50.0, start_probe=lambda: None) == 0
    assert line[0] == ("answer", "reboot", "refused", "asked together with a turn-off, which this run took")
    assert line[1][:3] == ("answer", "poweroff", "done") and line[-1][0] == "systemctl"
    line.clear()
    (checkout / "run" / "requests" / "poweroff").write_text("")
    (checkout / "run" / "requests" / "update").write_text("")
    ha.run(checkout, "http://127.0.0.1:9", now=60.0, start_probe=lambda: None,
           verbs={**ha.VERB, "update": lambda s, n, r, **_: ("current", "nothing newer", None, None)})
    assert [entry[:3] for entry in line if entry[0] == "answer"] == [
        ("answer", "update", "current"), ("answer", "poweroff", "refused")]
    assert not any(entry[0] in ("systemctl", "stop") for entry in line)


def test_stop_sautium_stops_the_node_as_the_machines_acts_do_and_leaves_the_machine_on(checkout, machine, monkeypatch):
    """The same stop — the node told, the backend, then PostgreSQL by its
    fast shutdown and its exit read — and nothing asked of logind: neither
    its right nor its act, nor the floor (stopped, the node asks nothing
    more: no loop to break). Parked, so the machine's next start starts it."""
    line, _ = machine

    def not_asked():
        raise AssertionError("Stop Sautium asks nothing of logind")
    monkeypatch.setattr(ha, "machine_power", not_asked)
    monkeypatch.setattr(ha, "machine_up", lambda: 30.0)
    monkeypatch.setattr(ha, "lingers", lambda: True)
    (checkout / "run" / "requests" / "stop").write_text("")
    assert ha.run(checkout, "http://127.0.0.1:9", now=50.0, start_probe=lambda: None) == 0
    assert line == [("answer", "stop", "done", "Sautium stops; this machine stays on"),
                    ("stop", "backend"), ("compose", "kill", "-s", "SIGINT", "postgres"),
                    ("compose", "stop", "postgres")]
    state = ha.load_state(checkout)
    assert state["parked"] == {"act": "stop", "at": 50.0, "boot": "boot-1"} and "unsent" not in state


def test_stop_sautium_is_refused_while_an_update_runs_or_where_the_node_would_not_start_with_the_machine(
        checkout, monkeypatch):
    monkeypatch.setattr(ha, "lingers", lambda: True)
    assert ha.verb_stop({"moving": {"name": "v0.4.0"}}, 1.0, checkout) == (
        "refused", "an update has not finished: nothing is stopped until it has", None, None)
    monkeypatch.setattr(ha, "lingers", lambda: False)
    assert ha.verb_stop({}, 1.0, checkout) == (
        "refused", f"after the machine's next start Sautium would stay stopped until you sign in to it: let its "
                   f"services run while you are signed out — run cd {checkout} && ./sautium power", None, None)


def test_stop_sautium_asked_with_an_update_or_with_a_machines_act(checkout, machine, monkeypatch):
    """One act a run, the one that ends most; an update first, and then none."""
    line, _ = machine
    monkeypatch.setattr(ha, "lingers", lambda: True)
    for name in ("stop", "reboot"):
        (checkout / "run" / "requests" / name).write_text("")
    assert ha.run(checkout, "http://127.0.0.1:9", now=50.0, start_probe=lambda: None) == 0
    assert line[0] == ("answer", "stop", "refused", "asked together with a restart, which this run took")
    assert line[1][:3] == ("answer", "reboot", "done") and line[-1] == ("systemctl", "--no-ask-password", "reboot")
    line.clear()
    (checkout / "run" / "requests" / "stop").write_text("")
    (checkout / "run" / "requests" / "update").write_text("")
    ha.run(checkout, "http://127.0.0.1:9", now=60.0, start_probe=lambda: None,
           verbs={**ha.VERB, "update": lambda s, n, r, **_: ("current", "nothing newer", None, None)})
    assert [entry for entry in line if entry[0] == "answer"] == [
        ("answer", "update", "current", "nothing newer"),
        ("answer", "stop", "refused", "asked together with an update: the update went first, and Sautium is "
                                      "left running")]
    assert not any(entry[0] in ("compose", "stop") for entry in line)


def test_a_stop_whose_database_did_not_stop_cleanly_starts_the_node_again(checkout, machine, monkeypatch):
    line, systemctl = machine
    monkeypatch.setattr(ha, "lingers", lambda: True)
    systemctl["database_exit"] = b"137\n"
    (checkout / "run" / "requests" / "stop").write_text("")
    assert ha.run(checkout, "http://127.0.0.1:9", now=50.0, start_probe=lambda: None) == 0
    assert line[-2][:5] == ("compose", "up", "-d", "--no-build", "--no-recreate")
    assert line[-1] == ("answer", "stop", "failed",
                        "the database did not stop cleanly (exit 137). Sautium was started again.")
    assert "parked" not in ha.load_state(checkout)


def test_the_node_stopped_by_stop_sautium_starts_with_the_machines_next_start(checkout, machine, monkeypatch):
    """Turned off at its button or unplugged after the stop: the boot unit's
    run starts it; in the same boot it stays stopped (./sautium starts it)."""
    line, _ = machine
    ha.save_state({"parked": {"act": "stop", "at": 1.0, "boot": "boot-1"}}, checkout)
    assert ha.run(checkout, "http://127.0.0.1:9", now=60.0, start_probe=lambda: None) == 0
    assert line == []
    monkeypatch.setattr(ha, "boot_id", lambda: "boot-2")
    assert ha.run(checkout, "http://127.0.0.1:9", now=60.0, start_probe=lambda: None) == 0
    assert line == [("compose", "up", "-d", "--no-build", "--no-recreate")]
    assert "parked" not in ha.load_state(checkout)


def test_the_machines_answers_are_never_said_again_at_a_later_run(checkout, monkeypatch):
    """A `done` said after the machine's start would read as a stop still
    to come; a refusal of its moment is no news later."""
    monkeypatch.setenv("SAUTIUM_HOST_STARTER_API", "1")
    (checkout / "run" / "requests" / "reboot").write_text("")
    ha.run(checkout, "http://127.0.0.1:9", now=10.0, start_probe=lambda: None,
           verbs={"reboot": lambda s, n, r: ("refused", "not allowed", None, None)})
    assert "unsent" not in ha.load_state(checkout)


def test_the_node_the_agent_stopped_is_started_after_the_machines_start_and_not_before(checkout, machine, monkeypatch):
    line, _ = machine
    ha.save_state({"parked": {"act": "reboot", "at": 1.0, "boot": "boot-1"}}, checkout)
    # the same boot: the machine is going down — nothing started
    assert ha.run(checkout, "http://127.0.0.1:9", now=60.0, start_probe=lambda: None) == 0
    assert line == [] and ha.load_state(checkout)["parked"]["boot"] == "boot-1"
    monkeypatch.setattr(ha, "boot_id", lambda: "boot-2")
    assert ha.run(checkout, "http://127.0.0.1:9", now=60.0, start_probe=lambda: None) == 0
    assert line == [("compose", "up", "-d", "--no-build", "--no-recreate")]
    assert "parked" not in ha.load_state(checkout)


def test_a_docker_not_up_at_the_machines_start_is_waited_for_by_the_boot_unit(checkout, machine, monkeypatch):
    line, _ = machine
    ha.save_state({"parked": {"act": "poweroff", "at": 1.0, "boot": "boot-1"}}, checkout)
    monkeypatch.setattr(ha, "boot_id", lambda: "boot-2")
    monkeypatch.setattr(ha, "compose", lambda *a, **k: subprocess.CompletedProcess(
        a, 1, b"", b"Cannot connect to the Docker daemon"))
    assert ha.run(checkout, "http://127.0.0.1:9", now=60.0, start_probe=lambda: None) == 3
    assert ha.load_state(checkout)["parked"]["act"] == "poweroff"
    # the boot unit starts the body again on a failure
    assert "Restart=on-failure" in ha.units(checkout)[f"{ha.UNIT}-boot.service"]
