"""More › This machine's Restart machine and Turn off machine (PI-POWER-1,
B-361) under Node: app-shell.js's own functions, driven with the host
answer's `machine` (routers/host.machine_state) in each of its states — the
buttons where the agent's last read lets both acts, the one command that
prints the missing step where it does not, what goes and what the agent
refused; nothing where the node has no agent but on the Linux file's node,
which is told the agent brings them. The question, the node's refusal and
what follows a request (the report on every other page:
test_change_reports). Words are drafts (level C)."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SOURCE = (REPO / "backend" / "static" / "app-shell.js").read_text(encoding="utf-8")
AUTH_JS = (REPO / "backend" / "static" / "auth.js").read_text(encoding="utf-8")
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")


def _block(head: str, end: str = "\n  }\n") -> str:
    start = SOURCE.index(f"\n  {head}") + 1
    return SOURCE[start:SOURCE.index(end, start) + len(end)]


def _console_command() -> str:
    start = AUTH_JS.index("  const PAIR_IN_CONTAINER = ")
    return AUTH_JS[start:AUTH_JS.index("\n  };\n", start) + len("\n  };\n")]


def _text(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html)).strip()


def _node(driver: str) -> dict:
    proc = subprocess.run([NODE, "-e", driver], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


PRELUDE = r"""
'use strict';
const escapeProfileHtml = s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
const escapeHtml = escapeProfileHtml;
const window = { Sautium: { console: null } };
"""

ALLOWED = {"read": True, "acts": {"reboot": True, "poweroff": True}, "missing": None, "held": [],
           "going": None, "said": None}


def _parts(cases: dict) -> dict:
    fns = "\n".join([_console_command(), "window.Sautium.consoleCommand = consoleCommand;",
                     _block("function copyButtonHtml(attr, label) {"), _block("function consoleCommandHtml(args) {"),
                     _block("const MACHINE_GOING = {", "\n  };\n"), _block("function machinePowerParts(host) {")])
    driver = PRELUDE + fns + r"""
const out = {};
for (const [name, [place, machine]] of Object.entries(%s)) {
  window.Sautium.console = place;
  out[name] = machinePowerParts({ machine });
}
process.stdout.write(JSON.stringify(out));
""" % json.dumps(cases)
    return _node(driver)


AGENT = {"kind": "agent", "folder": "/home/u/sautium"}


def test_the_buttons_stand_where_the_agents_read_lets_both_acts():
    out = _parts({
        "allowed": [AGENT, ALLOWED],
        "asked": [AGENT, {**ALLOWED, "going": {"act": "poweroff", "stage": "asked"}}],
        "stopping": [AGENT, {**ALLOWED, "going": {"act": "reboot", "stage": "stopping"}}],
        "refused": [AGENT, {**ALLOWED, "said": {"act": "reboot", "outcome": "floor",
                                                "detail": "this machine was restarted from Sautium 3 min ago; <b>"}}],
    })
    assert out["allowed"] == {"rows": "", "buttons": (
        '<div class="btn-row"><button class="btn btn-secondary" type="button" data-action="machine-reboot">'
        'Restart machine</button><button class="btn btn-secondary" type="button" data-action="machine-poweroff">'
        'Turn off machine</button></div>')}
    assert _text(out["asked"]["rows"]) == "Turn off asked…"
    assert out["asked"]["buttons"].count(" disabled>") == 2
    assert _text(out["stopping"]["rows"]) == "Restarting: Sautium is stopping, then this machine restarts."
    # the agent's words, escaped: a refusal's detail is text
    assert _text(out["refused"]["rows"]) == "Not restarted: this machine was restarted from Sautium 3 min ago; &lt;b&gt;"
    assert " disabled" not in out["refused"]["buttons"]


def test_what_is_missing_is_said_with_the_one_command_and_check_again():
    out = _parts({
        "right": [AGENT, {**ALLOWED, "acts": {"reboot": False, "poweroff": False}, "missing": "right"}],
        "linger, before the agent's folder": [{"kind": "agent", "folder": None},
                                              {**ALLOWED, "acts": {"reboot": False, "poweroff": False},
                                               "missing": "linger"}],
        "held": [AGENT, {**ALLOWED, "acts": {"reboot": False, "poweroff": False}, "missing": "held",
                         "held": [{"who": "unattended-upgrades", "why": "Upgrading <packages>"}]}],
        "refused, right gone since": [AGENT, {**ALLOWED, "acts": {"reboot": False, "poweroff": False},
                                              "missing": "right", "said": {"act": "poweroff", "outcome": "refused",
                                                                           "detail": "logind answered challenge"}}],
    })
    check = ('<div class="btn-row single"><button class="btn btn-secondary" type="button" '
             'data-action="machine-power-check">Check again</button></div>')
    assert {case["buttons"] for case in out.values()} == {check}
    assert _text(out["right"]["rows"]) == (
        "Restarting or turning off this machine from here needs one step on it, by its administrator: run "
        "cd /home/u/sautium &amp;&amp; ./sautium power Copy , then Check again.")
    assert _text(out["linger, before the agent's folder"]["rows"]) == (
        "Restarting or turning off this machine from here needs one step on it, by its administrator: run "
        "./sautium power in the folder Sautium was installed in Copy , then Check again.")
    assert _text(out["held"]["rows"]) == (
        "Restarting or turning off this machine from here waits: another program holds its shutdown "
        "(unattended-upgrades: Upgrading &lt;packages&gt;).")
    assert _text(out["refused, right gone since"]["rows"]).startswith(
        "Not turned off: logind answered challenge Restarting or turning off")


def test_no_agent_no_buttons_and_the_linux_files_node_is_told_the_agent_brings_them():
    out = _parts({
        "linux, no agent": [{"kind": "linux", "folder": None}, None],
        "launcher": [{"kind": "launcher"}, None],
        "set up by hand": [{"kind": "by_hand"}, None],
        "an agent not read yet": [AGENT, {**ALLOWED, "read": False, "acts": {"reboot": False, "poweroff": False}}],
    })
    assert _text(out["linux, no agent"]["rows"]) == (
        "Restarting or turning off this machine from here comes with the host agent: install it with ./sautium "
        "in the folder Sautium was installed in Copy")
    for name in ("launcher", "set up by hand", "an agent not read yet"):
        assert out[name] == {"rows": "", "buttons": ""}, name
    # the Hardware group carries them, and This machine's actions run them
    assert "const power = machinePowerParts(host);" in SOURCE
    assert "hardware: machineHardwareGroup(hw, sync, host)," in SOURCE
    for action in ("'machine-reboot': () => machineAct('reboot', hw.stop_wait),",
                   "'machine-poweroff': () => machineAct('poweroff', hw.stop_wait),",
                   "'machine-power-check': () => fetch('/api/host/power', { method: 'POST' }),"):
        assert action in SOURCE


WAIT = "If an analysis is running, it first finishes the track it is on: this can take a few minutes on this machine."


def test_the_question_names_what_stops_and_what_follows_says_how_it_ends():
    driver = PRELUDE + r"""
const asked = [], told = [], dialogs = [], posted = [];
let answer = { ok: true, json: async () => ({ asked: 'x' }) };
const confirmDestructive = async q => { asked.push(q); return true; };
const notifyDialog = async d => { dialogs.push(d); };
const notices = { toast: t => told.push(t), ownChange: () => 'page-1' };
const fetch = async (url, init) => { posted.push([url, init.method]); return answer; };
""" + _block("async function machineAct(verb, wait) {") + r"""
(async () => {
  await machineAct('reboot', null);
  await machineAct('poweroff', %s);
  answer = { ok: false, status: 409, json: async () => ({ detail: 'A backup is being made. <i>' }) };
  await machineAct('poweroff', null);
  process.stdout.write(JSON.stringify({ asked, told, dialogs, posted }));
})();
""" % json.dumps(WAIT)
    out = _node(driver)
    assert out["asked"] == [
        {"title": "Restart this machine?",
         "message": "Music stops and Sautium stops, then the whole machine restarts: HQPlayer, the disks and "
                    "everything else on it. Sautium is back in a few minutes.",
         "confirmText": "Restart"},
        {"title": "Turn off this machine?",
         "message": "Music stops and Sautium stops, then the machine turns off. Sautium comes back when the machine "
                    f"is turned on again. {WAIT}",
         "confirmText": "Turn off"},
        {"title": "Turn off this machine?",
         "message": "Music stops and Sautium stops, then the machine turns off. Sautium comes back when the machine "
                    "is turned on again.",
         "confirmText": "Turn off"}]
    assert out["posted"] == [["/api/host/reboot?act=page-1", "POST"], ["/api/host/poweroff?act=page-1", "POST"],
                             ["/api/host/poweroff?act=page-1", "POST"]]
    assert out["told"] == [
        {"kind": "info", "title": "Restarting this machine",
         "text": "Sautium stops first. This page reconnects by itself when it is back."},
        {"kind": "error", "title": "Not turned off", "text": "A backup is being made. &lt;i&gt;"}]
    assert out["dialogs"] == [{"title": "Turning off", "kind": "info", "message": (
        f"Sautium stops first, then this machine turns off. {WAIT} Unplug it only once it is off: on a Raspberry "
        "Pi, when its fan has stopped and its green light has gone out.")}]

