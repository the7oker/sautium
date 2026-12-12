"""More › This machine's Stop Sautium (beside Restart Sautium) and Restart
machine and Turn off machine (under Hardware) (PI-POWER-1, B-361):
app-shell.js's own functions, driven with the host answer's `machine`
(routers/host.machine_state) in each of its states — the buttons where the
agent's last read lets the acts, Stop Sautium where only logind's right is
missing, the one command that prints the missing step, the floor's countdown
under the machine's two, what goes and what the agent refused; nothing where the node has no agent but on the Linux file's node,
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


def _until(head: str, before: str) -> str:
    start = SOURCE.index(f"\n  {head}") + 1
    return SOURCE[start:SOURCE.index(before, start)]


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

ALLOWED = {"read": True, "acts": {"stop": True, "reboot": True, "poweroff": True}, "missing": None, "held": [],
           "going": None, "said": None}
NO_RIGHT = {"stop": True, "reboot": False, "poweroff": False}
NONE = {"stop": False, "reboot": False, "poweroff": False}


def _parts(cases: dict) -> dict:
    """Each case: [the console's place, the host answer's machine, the floor holding]."""
    fns = "\n".join([_console_command(), "window.Sautium.consoleCommand = consoleCommand;",
                     _block("function copyButtonHtml(attr, label) {"), _block("function consoleCommandHtml(args) {"),
                     _until("const MACHINE_GOING = {", "\n  // The floor's countdown on This machine")])
    driver = PRELUDE + fns + r"""
const out = {};
for (const [name, [place, machine, floor]] of Object.entries(%s)) {
  window.Sautium.console = place;
  out[name] = { ...machinePowerParts({ machine }, !!floor), stop: machineStopParts({ machine }) };
}
process.stdout.write(JSON.stringify(out));
""" % json.dumps(cases)
    return _node(driver)


AGENT = {"kind": "agent", "folder": "/home/u/sautium"}

STOP = '<button class="btn btn-secondary" type="button" data-action="machine-stop">Stop Sautium</button>'
CHECK = ('<button class="btn btn-secondary" type="button" data-action="machine-power-check">'
         'Check again</button>')
PAIR = ('<div class="btn-row"><button class="btn btn-secondary" type="button" data-action="machine-reboot">'
        'Restart machine</button><button class="btn btn-secondary" type="button" data-action="machine-poweroff">'
        'Turn off machine</button></div>')
NO_STOP = {"row": "", "button": ""}


def test_the_buttons_stand_where_the_agents_read_lets_the_acts():
    out = _parts({
        "allowed": [AGENT, ALLOWED],
        "asked": [AGENT, {**ALLOWED, "going": {"act": "poweroff", "stage": "asked"}}],
        "stopping": [AGENT, {**ALLOWED, "going": {"act": "reboot", "stage": "stopping"}}],
        "stop stopping": [AGENT, {**ALLOWED, "going": {"act": "stop", "stage": "stopping"}}],
        "refused": [AGENT, {**ALLOWED, "said": {"act": "reboot", "outcome": "floor",
                                                "detail": "this machine was restarted from Sautium 3 min ago; <b>"}}],
        "stop failed": [AGENT, {**ALLOWED, "said": {"act": "stop", "outcome": "failed",
                                                    "detail": "the database did not stop cleanly (exit 137). "
                                                              "Sautium was started again."}}],
    })
    # the machine's two in Hardware; Stop Sautium the Sautium group's
    assert out["allowed"] == {"rows": "", "buttons": PAIR, "note": "", "stop": {"row": "", "button": STOP}}
    assert _text(out["asked"]["rows"]) == "Turn off asked…" and out["asked"]["stop"]["row"] == ""
    assert out["asked"]["buttons"].count(" disabled>") == 2
    assert out["asked"]["stop"]["button"] == STOP.replace('"machine-stop">', '"machine-stop" disabled>')
    # each act's line in its own group
    assert out["stop stopping"]["rows"] == "" and _text(out["stop stopping"]["stop"]["row"]) == (
        "Stopping: music first, then Sautium. This page loses it once it has stopped.")
    assert out["stop stopping"]["buttons"].count(" disabled>") == 2
    assert _text(out["stop failed"]["stop"]["row"]) == (
        "Not stopped: the database did not stop cleanly (exit 137). Sautium was started again.")
    assert _text(out["stopping"]["rows"]) == "Restarting: Sautium is stopping, then this machine restarts."
    # the agent's words, escaped: a refusal's detail is text
    assert _text(out["refused"]["rows"]) == "Not restarted: this machine was restarted from Sautium 3 min ago; &lt;b&gt;"
    assert " disabled" not in out["refused"]["buttons"]


def test_within_the_floor_the_machines_two_stand_disabled_with_the_time_left_under_them():
    """Shown, not hidden; the digits are the clock's to write, so the markup
    is the same from one second to the next (the group is not drawn again)."""
    out = _parts({"floor": [AGENT, ALLOWED, True], "a stop going": [AGENT, {**ALLOWED, "going": {
        "act": "stop", "stage": "asked"}}, True]})
    assert out["floor"]["buttons"] == PAIR.replace('type="button" data-action="machine-reboot">',
                                                   'type="button" data-action="machine-reboot" disabled>').replace(
        'data-action="machine-poweroff">', 'data-action="machine-poweroff" disabled>')
    assert out["floor"]["note"] == (
        '<div class="helper-line" data-machine-floor-line>Protected for <span class="mono" data-machine-floor>'
        "</span> more after this machine's start, so a stuck request cannot restart it again and again. "
        "Stop Sautium works now.</div>")
    assert out["floor"]["stop"] == {"row": "", "button": STOP}           # Stop Sautium has no floor
    assert out["a stop going"]["buttons"].count(" disabled>") == 2


def test_what_is_missing_is_said_with_the_one_command_and_check_again():
    out = _parts({
        "right": [AGENT, {**ALLOWED, "acts": NO_RIGHT, "missing": "right"}],
        "linger, before the agent's folder": [{"kind": "agent", "folder": None},
                                              {**ALLOWED, "acts": NONE, "missing": "linger"}],
        "held": [AGENT, {**ALLOWED, "acts": NO_RIGHT, "missing": "held",
                         "held": [{"who": "unattended-upgrades", "why": "Upgrading <packages>"}]}],
        "refused, right gone since": [AGENT, {**ALLOWED, "acts": NO_RIGHT,
                                              "missing": "right", "said": {"act": "poweroff", "outcome": "refused",
                                                                           "detail": "logind answered challenge"}}],
    })
    assert {case["buttons"] for case in out.values()} == {f'<div class="btn-row single">{CHECK}</div>'}
    # Stop Sautium needs no right of logind's: in its own group where only that is missing
    assert [out[k]["stop"]["button"] for k in ("right", "held", "refused, right gone since")] == [STOP] * 3
    assert out["linger, before the agent's folder"]["stop"] == NO_STOP
    assert _text(out["right"]["rows"]) == (
        "Restarting or turning off this machine from here needs one step on it, by its administrator: run "
        "cd /home/u/sautium &amp;&amp; ./sautium power Copy , then Check again.")
    assert _text(out["linger, before the agent's folder"]["rows"]) == (
        "Stopping Sautium, restarting or turning off this machine from here needs one step on it, by its "
        "administrator, so that Sautium starts again with the machine: run ./sautium power in the folder Sautium "
        "was installed in Copy , then Check again.")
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
        "an agent not read yet": [AGENT, {**ALLOWED, "read": False, "acts": NONE}],
    })
    assert _text(out["linux, no agent"]["rows"]) == (
        "Stopping Sautium, restarting or turning off this machine from here comes with the host agent: install it "
        "with ./sautium in the folder Sautium was installed in Copy")
    for name in ("launcher", "set up by hand", "an agent not read yet"):
        assert out[name] == {"rows": "", "buttons": "", "note": "", "stop": NO_STOP}, name
    # the Hardware group carries the two, the floor read off the clock; This machine's actions run them
    assert "const power = machinePowerParts(host, floor);" in SOURCE
    assert "hardware: machineHardwareGroup(hw, sync, host, floor.holds())," in SOURCE
    assert "extra: power.note," in SOURCE
    for action in ("'machine-stop': () => machineAct('stop', hw.stop_wait),",
                   "'machine-reboot': () => machineAct('reboot', hw.stop_wait),",
                   "'machine-poweroff': () => machineAct('poweroff', hw.stop_wait),",
                   "const r = await fetch('/api/host/power', { method: 'POST' });"):
        assert action in SOURCE


def test_stop_sautium_stands_beside_restart_sautium():
    """The owner's word (2026-12-12): in the Sautium group, two a row — the
    trail's Support, where a listener stopped, on a row of its own."""
    fns = "\n".join([_block("function settingsGroup({"), _until("const MACHINE_GOING = {",
                                                                "\n  // Restart machine and Turn off machine, for"),
                     _block("function machineSautiumGroup(hw, host) {")])
    driver = PRELUDE + r"""
const hwSoftwareRow = () => '<div class="form-row">Version</div>';
const machineStoppedRows = hw => (hw.listeners_stopped.length ? '<div class="form-row">Stopped</div>' : '');
""" + fns + r"""
const allowed = %s;
const buttons = html => html.slice(html.indexOf('<div class="btn-row'), -'</section>'.length);
process.stdout.write(JSON.stringify({
  both: buttons(machineSautiumGroup({ restartable: true, listeners_stopped: [] }, { machine: allowed })),
  trail: buttons(machineSautiumGroup({ restartable: true, listeners_stopped: [1] }, { machine: allowed })),
  noAgent: buttons(machineSautiumGroup({ restartable: true, listeners_stopped: [] }, { machine: null })),
  stopping: machineSautiumGroup({ restartable: true, listeners_stopped: [] },
                                { machine: { ...allowed, going: { act: 'stop', stage: 'stopping' } } }),
}));
""" % json.dumps(ALLOWED)
    out = _node(driver)
    restart = '<button class="btn btn-secondary" type="button" data-action="restart-node">Restart Sautium</button>'
    assert out["both"] == f'<div class="btn-row">{restart}{STOP}</div>'
    assert out["trail"] == (
        '<div class="btn-row"><button class="btn btn-primary" type="button" data-action="restart-node" '
        f'data-guide="listen_stopped">Restart Sautium</button>{STOP}</div><div class="btn-row single">'
        '<button class="btn btn-secondary" type="button" data-action="machine-support">Support</button></div>')
    assert out["noAgent"] == f'<div class="btn-row single">{restart}</div>'
    assert "Stopping: music first, then Sautium." in out["stopping"]
    assert '"machine-stop" disabled>' in out["stopping"]


CLOCK = r"""
'use strict';
let now = 0, timers = [], fetched = 0, nextId = 1;
const performance = { now: () => now };
const setTimeout = (fn, ms) => { const t = { id: nextId++, at: now + ms, fn }; timers.push(t); return t.id; };
const clearTimeout = id => { timers = timers.filter(t => t.id !== id); };
const fetch = () => { fetched += 1; };
const document = { hidden: false };
const digits = { textContent: '' };
let shown = true;
const root = { querySelectorAll: () => (shown ? [digits] : []), querySelector: () => (shown ? digits : null) };
const run = until => {
  for (;;) {
    timers.sort((a, b) => a.at - b.at);
    const t = timers[0];
    if (!t || t.at > until) break;
    timers.shift();
    now = t.at;
    t.fn();
  }
  now = until;
};
"""


def test_the_floors_countdown_writes_the_time_left_and_ends_on_the_deadline_reading_nothing():
    driver = CLOCK + _block("function machineFloorClock(root, ended) {") + r"""
const out = { said: [], ended: 0 };
const clock = machineFloorClock(root, () => { out.ended += 1; shown = false; clock.follow(); });
now = 5000.4;
clock.set(462);
clock.follow();
out.said.push(digits.textContent, clock.holds());
run(now + 1000); out.said.push(digits.textContent);
run(now + 61000); out.said.push(digits.textContent);
// hidden: no tick; shown again: the deadline's time, not a resumed count
document.hidden = true; clock.follow();
out.hiddenTimers = timers.length;
run(now + 120000); out.said.push(digits.textContent);
document.hidden = false; clock.follow(); out.said.push(digits.textContent);
run(now + 400000);
out.holds = clock.holds(); out.timers = timers.length; out.fetched = fetched;
// ended while hidden: the digits still standing, shown again ends it
shown = true; out.ended = 0;
clock.set(3); clock.follow(); document.hidden = true; clock.follow();
now += 5000; document.hidden = false; clock.follow();
out.endedHidden = out.ended;
// the screen left: no tick stays
shown = true; clock.set(100); clock.follow(); clock.stop(); out.afterStop = timers.length;
process.stdout.write(JSON.stringify(out));
"""
    out = _node(driver)
    assert out["said"] == ["7:42", True, "7:41", "6:40", "6:40", "4:40"]
    assert out["hiddenTimers"] == 0
    assert out["ended"] == 1 and out["holds"] is False and out["timers"] == 0
    assert out["fetched"] == 0                                   # a display: never a read of the node
    assert out["endedHidden"] == 1
    assert out["afterStop"] == 0


def test_the_screen_counts_from_the_host_answer_and_stops_the_clock_when_it_leaves():
    block = SOURCE[SOURCE.index("  async function renderMachine(root) {"):]
    block = block[:block.index("\n  }\n", block.index("const ACTIONS = {"))]
    assert "const floor = machineFloorClock(body, () => draw());" in block
    assert "floor.set(said.machine ? said.machine.floor_left : 0);" in block
    assert "      floor.follow();\n      if (!moved) return;" in block
    assert "document.addEventListener('visibilitychange', floorSeen);" in block
    assert ("subs.add({ abort: () => { document.removeEventListener('visibilitychange', floorSeen); "
            "floor.stop(); } });") in block


WAIT = "If an analysis is running, it first finishes the track it is on: this can take a few minutes on this machine."


def test_the_question_names_what_stops_and_what_follows_says_how_it_ends():
    driver = PRELUDE + r"""
const asked = [], told = [], dialogs = [], posted = [];
let answer = { ok: true, json: async () => ({ asked: 'x' }) };
const confirmDestructive = async q => { asked.push(q); return true; };
const notifyDialog = async d => { dialogs.push(d); };
const notices = { toast: t => told.push(t), ownChange: () => 'page-1' };
const fetch = async (url, init) => { posted.push([url, init.method]); return answer; };
""" + "\n".join([_console_command(), "window.Sautium.consoleCommand = consoleCommand;",
                 _until("const MACHINE_NOT = ", "\n  const machineCheckButton"),
                 _block("async function machineAct(verb, wait) {")]) + r"""
(async () => {
  window.Sautium.console = %s;
  await machineAct('reboot', null);
  await machineAct('poweroff', %s);
  await machineAct('stop', %s);
  window.Sautium.console = { kind: 'agent', folder: null };
  await machineAct('stop', null);
  answer = { ok: false, status: 409, json: async () => ({ detail: 'A backup is being made. <i>' }) };
  await machineAct('poweroff', null);
  await machineAct('stop', null);
  process.stdout.write(JSON.stringify({ asked, told, dialogs, posted }));
})();
""" % (json.dumps(AGENT), json.dumps(WAIT), json.dumps(WAIT))
    out = _node(driver)
    assert out["asked"][:2] == [
        {"title": "Restart this machine?",
         "message": "Music stops and Sautium stops, then the whole machine restarts: HQPlayer, the disks and "
                    "everything else on it. Sautium is back in a few minutes.",
         "confirmText": "Restart"},
        {"title": "Turn off this machine?",
         "message": "Music stops and Sautium stops, then the machine turns off. Sautium comes back when the machine "
                    f"is turned on again. {WAIT}",
         "confirmText": "Turn off"}]
    assert out["asked"][4] == {
        "title": "Turn off this machine?",
        "message": "Music stops and Sautium stops, then the machine turns off. Sautium comes back when the machine "
                   "is turned on again.",
        "confirmText": "Turn off"}
    assert out["asked"][5] == out["asked"][3]
    again = ("Sautium starts again with this machine's next start, or on the machine run "
             "<code>cd /home/u/sautium &amp;&amp; ./sautium</code>.")
    assert out["asked"][2:4] == [
        {"title": "Stop Sautium?",
         "message": f"Music stops and Sautium stops; this machine stays on. {WAIT} Once Sautium has stopped it is "
                    f"safe to turn this machine off at its button or to unplug it. {again}",
         "confirmText": "Stop Sautium"},
        {"title": "Stop Sautium?",
         "message": "Music stops and Sautium stops; this machine stays on. Once Sautium has stopped it is safe to "
                    "turn this machine off at its button or to unplug it. Sautium starts again with this machine's "
                    "next start, or on the machine run <code>./sautium</code> in the folder Sautium was installed in.",
         "confirmText": "Stop Sautium"}]
    assert out["posted"] == [["/api/host/reboot?act=page-1", "POST"], ["/api/host/poweroff?act=page-1", "POST"],
                             ["/api/host/stop?act=page-1", "POST"], ["/api/host/stop?act=page-1", "POST"],
                             ["/api/host/poweroff?act=page-1", "POST"], ["/api/host/stop?act=page-1", "POST"]]
    assert out["told"] == [
        {"kind": "info", "title": "Restarting this machine",
         "text": "Sautium stops first. This page reconnects by itself when it is back."},
        {"kind": "error", "title": "Not turned off", "text": "A backup is being made. &lt;i&gt;"},
        {"kind": "error", "title": "Not stopped", "text": "A backup is being made. &lt;i&gt;"}]
    assert out["dialogs"] == [
        {"title": "Turning off", "kind": "info", "message": (
            f"Sautium stops first, then this machine turns off. {WAIT} Unplug it only once it is off: on a "
            "Raspberry Pi, when its fan has stopped and its green light has gone out.")},
        {"title": "Stopping Sautium", "kind": "info", "message": (
            f"Music stops first, then Sautium. {WAIT} This page loses it once it has stopped: give it a minute "
            f"more, then it is safe to turn this machine off at its button or to unplug it. {again}")},
        {"title": "Stopping Sautium", "kind": "info", "message": (
            "Music stops first, then Sautium. This page loses it once it has stopped: give it a minute more, then "
            "it is safe to turn this machine off at its button or to unplug it. Sautium starts again with this "
            "machine's next start, or on the machine run <code>./sautium</code> in the folder Sautium was "
            "installed in.")}]

