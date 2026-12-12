"""More › This machine's Stop Sautium (beside Restart Sautium) and Restart
machine and Turn off machine (under Hardware) (PI-POWER-1, B-361):
app-shell.js's own functions, driven with the host answer's `machine`
(routers/host.machine_state) in each of its states — the buttons where the
agent's last read lets the acts, Stop Sautium where only logind's right is
missing, the one command that prints the missing step, the floor's countdown
under the machine's two, what goes and what the agent refused; nothing where the node has no agent but on the Linux file's node,
which is told the agent brings them. The question, the node's refusal and
what follows a request (the report on every other page:
test_change_reports). The owner's words, 2026-12-12."""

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
                     _until("const machineSince = ", "\n  // The captions' clocks on This machine")])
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
STOP_OFF = STOP.replace('"machine-stop">', '"machine-stop" disabled>')
CHECK = ('<button class="btn btn-secondary" type="button" data-action="machine-power-check">'
         'Check again</button>')
PAIR = ('<div class="btn-row"><button class="btn btn-secondary" type="button" data-action="machine-reboot">'
        'Restart machine</button><button class="btn btn-secondary" type="button" data-action="machine-poweroff">'
        'Turn off machine</button></div>')
PAIR_OFF = PAIR.replace('"machine-reboot">', '"machine-reboot" disabled>').replace(
    '"machine-poweroff">', '"machine-poweroff" disabled>')
NO_STOP = {"row": "", "button": "", "note": ""}
SINCE = '<span class="mono" data-machine-since></span>'


def _caption(html: str) -> str:
    return f'<div class="helper-line" data-machine-hold>{html}</div>'


def test_the_buttons_stand_where_the_agents_read_lets_the_acts():
    out = _parts({
        "allowed": [AGENT, ALLOWED],
        "refused": [AGENT, {**ALLOWED, "said": {"act": "reboot", "outcome": "floor",
                                                "detail": "this machine was restarted from Sautium 3 min ago; <b>"}}],
        "stop failed": [AGENT, {**ALLOWED, "said": {"act": "stop", "outcome": "failed",
                                                    "detail": "the database did not stop cleanly (exit 137). "
                                                              "Sautium was started again."}}],
    })
    # the machine's two in Hardware; Stop Sautium the Sautium group's
    assert out["allowed"] == {"rows": "", "buttons": PAIR, "note": "",
                              "stop": {"row": "", "button": STOP, "note": ""}}
    # what the agent answered is the card's line, in the act's own group; nothing is held back by it
    assert _text(out["stop failed"]["stop"]["row"]) == (
        "Not stopped: the database did not stop cleanly (exit 137). Sautium was started again.")
    assert out["stop failed"]["rows"] == "" and out["stop failed"]["stop"]["button"] == STOP
    # the agent's words, escaped: a refusal's detail is text
    assert _text(out["refused"]["rows"]) == "Not restarted: this machine was restarted from Sautium 3 min ago; &lt;b&gt;"
    assert out["refused"]["buttons"] == PAIR and out["refused"]["stop"]["row"] == ""


def test_an_act_under_way_says_itself_and_its_time_under_every_button_it_holds_back():
    """The owner's word (2026-12-12): why and how long, under the disabled
    buttons in each group — never above them in the card. The time is the
    clock's to write (machineClock), from the answer's since_s."""
    going = {(act, stage): [AGENT, {**ALLOWED, "going": {"act": act, "stage": stage, "since_s": 12}}]
             for act in ("stop", "reboot", "poweroff") for stage in ("asked", "stopping")}
    out = _parts({f"{act} {stage}": case for (act, stage), case in going.items()})
    words = {
        "stop asked": f"Stop asked {SINCE} ago: waiting for the host agent to take it.",
        "stop stopping": f"Stopping for {SINCE}: music first, then Sautium. This page loses it once Sautium "
                         "has stopped.",
        "reboot asked": f"Restart asked {SINCE} ago: waiting for the host agent to take it.",
        "reboot stopping": f"Restarting for {SINCE}: Sautium stops, then this machine restarts. This page comes "
                           "back with Sautium.",
        "poweroff asked": f"Turn off asked {SINCE} ago: waiting for the host agent to take it.",
        "poweroff stopping": f"Turning off for {SINCE}: Sautium stops, then this machine turns off.",
    }
    for name, said in words.items():
        assert out[name] == {"rows": "", "buttons": PAIR_OFF, "note": _caption(said),
                             "stop": {"row": "", "button": STOP_OFF, "note": _caption(said)}}, name


def test_an_update_or_a_backup_holds_the_three_back_and_says_until_when():
    out = _parts({
        "update": [AGENT, {**ALLOWED, "busy": {"why": "update", "since_s": 40}}],
        "backup": [AGENT, {**ALLOWED, "busy": {"why": "backup", "since_s": 95}}, True],
        "backup, held too": [AGENT, {**ALLOWED, "acts": NO_RIGHT, "missing": "held",
                                     "held": [{"who": "apt", "why": "upgrading"}],
                                     "busy": {"why": "backup", "since_s": 95}}],
    })
    assert out["update"]["buttons"] == PAIR_OFF and out["update"]["stop"]["button"] == STOP_OFF
    assert out["update"]["note"] == _caption(f"Sautium is updating: these come back when it is back. {SINCE} so far.")
    assert out["update"]["stop"]["note"] == _caption(
        f"Sautium is updating: Stop Sautium comes back when it is back. {SINCE} so far.")
    # a backup's words win the floor's: the floor that ends behind it is not said
    assert out["backup"]["buttons"] == PAIR_OFF and out["backup"]["stop"]["button"] == STOP_OFF
    assert out["backup"]["note"] == _caption(f"A backup is being made: these come back when it ends. {SINCE} so far.")
    assert out["backup"]["stop"]["note"] == _caption(
        f"A backup is being made: Stop Sautium comes back when it ends. {SINCE} so far.")
    assert "data-machine-floor" not in json.dumps(out["backup"])
    assert out["backup, held too"]["note"] == out["backup"]["note"]
    assert out["backup, held too"]["buttons"] == PAIR_OFF + f'<div class="btn-row single">{CHECK}</div>'


def test_another_programs_hold_on_the_shutdown_is_said_under_the_two_it_holds_back():
    out = _parts({"held": [AGENT, {**ALLOWED, "acts": NO_RIGHT, "missing": "held",
                                   "held": [{"who": "unattended-upgrades", "why": "Upgrading <packages>"}]}, True]})
    held = out["held"]
    assert held["rows"] == ""
    assert held["buttons"] == PAIR_OFF + f'<div class="btn-row single">{CHECK}</div>'
    assert held["note"] == _caption(
        "Another program holds this machine's shutdown (unattended-upgrades: Upgrading &lt;packages&gt;): these "
        "come back when it lets go and Check again reads it.")
    # Stop Sautium needs no right of logind's: it stays
    assert held["stop"] == {"row": "", "button": STOP, "note": ""}


def test_within_the_floor_the_machines_two_stand_disabled_with_the_time_left_under_them():
    """Shown, not hidden; the digits are the clock's to write, so the markup
    is the same from one second to the next (the group is not drawn again)."""
    out = _parts({"floor": [AGENT, ALLOWED, True], "a stop going": [AGENT, {**ALLOWED, "going": {
        "act": "stop", "stage": "asked", "since_s": 0}}, True]})
    assert out["floor"]["buttons"] == PAIR_OFF
    assert out["floor"]["note"] == _caption(
        'Protected for <span class="mono" data-machine-floor></span> more after this machine\'s start, so a stuck '
        "request cannot restart it again and again. Stop Sautium works now.")
    assert out["floor"]["stop"] == {"row": "", "button": STOP, "note": ""}      # Stop Sautium has no floor
    assert out["a stop going"]["buttons"] == PAIR_OFF
    assert "data-machine-floor" not in out["a stop going"]["note"]


def test_what_is_missing_is_said_with_the_one_command_and_check_again():
    out = _parts({
        "right": [AGENT, {**ALLOWED, "acts": NO_RIGHT, "missing": "right"}],
        "linger, before the agent's folder": [{"kind": "agent", "folder": None},
                                              {**ALLOWED, "acts": NONE, "missing": "linger"}],
        "refused, right gone since": [AGENT, {**ALLOWED, "acts": NO_RIGHT,
                                              "missing": "right", "said": {"act": "poweroff", "outcome": "refused",
                                                                           "detail": "logind answered challenge"}}],
    })
    assert {case["buttons"] for case in out.values()} == {f'<div class="btn-row single">{CHECK}</div>'}
    # Stop Sautium needs no right of logind's: in its own group where only that is missing
    assert [out[k]["stop"]["button"] for k in ("right", "refused, right gone since")] == [STOP] * 2
    assert out["linger, before the agent's folder"]["stop"] == NO_STOP
    assert _text(out["right"]["rows"]) == (
        "Restarting or turning off this machine from here needs one step on it, by its administrator: run "
        "cd /home/u/sautium &amp;&amp; ./sautium power Copy , then Check again.")
    assert _text(out["linger, before the agent's folder"]["rows"]) == (
        "Stopping Sautium, restarting or turning off this machine from here needs one step on it, by its "
        "administrator, so that Sautium starts again with the machine: run ./sautium power in the folder Sautium "
        "was installed in Copy , then Check again.")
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
    assert "hardware: machineHardwareGroup(hw, sync, host, clock.holds())," in SOURCE
    assert "extra: power.note," in SOURCE
    for action in ("'machine-stop': () => machineAct('stop', hw.stop_wait),",
                   "'machine-reboot': () => machineAct('reboot', hw.stop_wait),",
                   "'machine-poweroff': () => machineAct('poweroff', hw.stop_wait),",
                   "const r = await fetch('/api/host/power', { method: 'POST' });"):
        assert action in SOURCE


def test_stop_sautium_stands_beside_restart_sautium():
    """The owner's word (2026-12-12): in the Sautium group, two a row — the
    trail's Support, where a listener stopped, on a row of its own."""
    fns = "\n".join([_block("function settingsGroup({"), _until("const machineSince = ",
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
                                { machine: { ...allowed, going: { act: 'stop', stage: 'stopping', since_s: 3 } } }),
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
    # the caption under the buttons, never in the card above them
    assert out["stopping"].endswith(f'<div class="btn-row">{restart}{STOP_OFF}</div>' + _caption(
        f"Stopping for {SINCE}: music first, then Sautium. This page loses it once Sautium has stopped.")
        + "</section>")


CLOCK = r"""
'use strict';
let now = 0, timers = [], fetched = 0, nextId = 1;
const performance = { now: () => now };
const setTimeout = (fn, ms) => { const t = { id: nextId++, at: now + ms, fn }; timers.push(t); return t.id; };
const clearTimeout = id => { timers = timers.filter(t => t.id !== id); };
const fetch = () => { fetched += 1; };
const document = { hidden: false };
// What the drawn captions hold: the floor's digits, the time an act or a hold has run
const els = { '[data-machine-floor]': { textContent: '' }, '[data-machine-since]': { textContent: '' } };
const shown = new Set(['[data-machine-floor]']);
const digits = els['[data-machine-floor]'], since = els['[data-machine-since]'];
const root = { querySelectorAll: sel => (shown.has(sel) ? [els[sel]] : []),
               querySelector: sel => (shown.has(sel) ? els[sel] : null) };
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
    driver = CLOCK + _block("function machineClock(root, ended) {") + r"""
const out = { said: [], ended: 0 };
const clock = machineClock(root, () => { out.ended += 1; shown.delete('[data-machine-floor]'); clock.follow(); });
now = 5000.4;
clock.set(462, null);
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
shown.add('[data-machine-floor]'); out.ended = 0;
clock.set(3, null); clock.follow(); document.hidden = true; clock.follow();
now += 5000; document.hidden = false; clock.follow();
out.endedHidden = out.ended;
// the screen left: no tick stays
shown.add('[data-machine-floor]'); clock.set(100, null); clock.follow(); clock.stop(); out.afterStop = timers.length;
// a floor behind another hold (its digits not drawn): no tick for it
shown.clear(); clock.set(100, null); clock.follow(); out.unseenFloor = timers.length;
process.stdout.write(JSON.stringify(out));
"""
    out = _node(driver)
    assert out["said"] == ["7:42", True, "7:41", "6:40", "6:40", "4:40"]
    assert out["hiddenTimers"] == 0
    assert out["ended"] == 1 and out["holds"] is False and out["timers"] == 0
    assert out["fetched"] == 0                                   # a display: never a read of the node
    assert out["endedHidden"] == 1
    assert out["afterStop"] == 0
    assert out["unseenFloor"] == 0


def test_the_time_an_act_or_a_hold_has_run_counts_up_from_the_answer_reading_nothing():
    """An act asked, an update, a backup being made: how long so far, from
    the answer's since_s by this page's clock; one timer however long it
    runs, none hidden, none once its word ended it (the screen redrawn)."""
    driver = CLOCK + _block("function machineClock(root, ended) {") + r"""
shown.clear(); shown.add('[data-machine-since]');
const out = { said: [], ended: 0 };
const clock = machineClock(root, () => { out.ended += 1; });
now = 1000.7;
clock.set(0, 95);
clock.follow();
out.said.push(since.textContent, clock.holds());
run(now + 1000); out.said.push(since.textContent);
run(now + 3600 * 1000); out.said.push(since.textContent);
out.timersWhileCounting = timers.length;
document.hidden = true; clock.follow(); out.hiddenTimers = timers.length;
run(now + 30000);
document.hidden = false; clock.follow(); out.said.push(since.textContent);
// its word redrew the screen without the hold: the next answer states none
shown.clear(); clock.set(0, null); clock.follow();
out.timersAfter = timers.length; out.fetched = fetched; out.endedCalls = out.ended;
// a stop asked within the floor: both counted, one timer
shown.add('[data-machine-floor]'); shown.add('[data-machine-since]');
clock.set(30, 0); clock.follow(); out.both = [digits.textContent, since.textContent, timers.length];
run(now + 2000); out.both.push(digits.textContent, since.textContent, timers.length);
clock.stop();
process.stdout.write(JSON.stringify(out));
"""
    out = _node(driver)
    assert out["said"] == ["1:35", False, "1:36", "61:36", "62:06"]
    assert out["timersWhileCounting"] == 1 and out["hiddenTimers"] == 0
    assert out["timersAfter"] == 0 and out["fetched"] == 0 and out["endedCalls"] == 0
    assert out["both"] == ["0:30", "0:00", 1, "0:28", "0:02", 1]


def test_the_screen_counts_from_the_host_answer_and_stops_the_clock_when_it_leaves():
    block = SOURCE[SOURCE.index("  async function renderMachine(root) {"):]
    block = block[:block.index("\n  }\n", block.index("const ACTIONS = {"))]
    assert "const clock = machineClock(body, () => draw());" in block
    assert ("        const m = said.machine;\n        const since = m && (m.going || m.busy);\n"
            "        clock.set(m ? m.floor_left : 0, since ? since.since_s : null);") in block
    assert "      clock.follow();\n      if (!moved) return;" in block
    assert "document.addEventListener('visibilitychange', clockSeen);" in block
    assert ("subs.add({ abort: () => { document.removeEventListener('visibilitychange', clockSeen); "
            "clock.stop(); } });") in block
    # a backup's making begun or ended (backup.MAKING_CHANNEL) reads the answer again: the event, never a poll
    assert "libraryWake.onEvent('backup', live(readHw))," in block
    assert "setInterval" not in block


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
                    "everything else on it. Sautium is back in a minute or two.",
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

