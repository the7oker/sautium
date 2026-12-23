"""An update under way in the Web UI (UPDATE-STAGES-1, B-412): app-shell.js's
block "The update under way" cut from the file and run under Node over stubs
of the notices, the document and a clock the test turns. The node's word
(`update.running`) gives each stage while the node runs; while the node is
away the page keeps the last word it heard and counts on from it by its own
clock — the link's strip names the update and its expected length, not a
lost connection — with one timer at most, at the end of that length, none
while the page is hidden, and no read of the node at all; the reconnect's
snapshot ends it. The question before the update says the same length.
Skipped where Node is not."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SOURCE = (REPO / "backend" / "static" / "app-shell.js").read_text(encoding="utf-8")
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")


def _until(head: str, before: str) -> str:
    start = SOURCE.index(f"\n  {head}") + 1
    return SOURCE[start:SOURCE.index(before, start)]


def _block(head: str, end: str = "\n  }\n") -> str:
    start = SOURCE.index(f"\n  {head}") + 1
    return SOURCE[start:SOURCE.index(end, start) + len(end)]


PRELUDE = r"""
'use strict';
const escapeHtml = s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
const escapeProfileHtml = escapeHtml;
const fmtBytes = n => (n / 1024 ** 3).toFixed(1) + ' GB';
let clock = 0, wall = Date.UTC(2026, 11, 12, 19, 10), seq = 0, timers = [], fetched = 0;
const performance = { now: () => clock };
const RealDate = Date;
const DateStub = function (...a) { return a.length ? new RealDate(...a) : new RealDate(wall); };
DateStub.now = () => wall;
const setTimeout = (fn, ms) => { timers.push({ id: ++seq, at: clock + ms, fn }); return seq; };
const clearTimeout = id => { timers = timers.filter(t => t.id !== id); };
const fetch = () => { fetched += 1; return Promise.resolve({ ok: true }); };
const on = {};
let clocksWords = '';
const window = { addEventListener: (t, f) => { (on[t] = on[t] || []).push(f); },
                 Sautium: { auth: { clocksApart: () => clocksWords } } };
const row = { dataset: {}, innerHTML: '' };
let rowShown = true;
const document = {
  hidden: false,
  addEventListener: (t, f) => { (on[t] = on[t] || []).push(f); },
  querySelectorAll: sel => (sel === '[data-notice-state="update"]' && rowShown ? [row] : []),
};
let items = new Map(), strip = null;
const resolved = [];
const notices = {
  get: key => items.get(key) || null,
  resolve: (key, tag) => resolved.push([key, tag]),
  strip: (key, html) => { if (key === 'link') strip = html; },
};
const NOTICE_COPY = {};
const out = {};
const fire = (type, detail) => (on[type] || []).forEach(f => f({ detail }));
const snapshot = list => { items = new Map(list.map(n => [n.key, n])); fire('sautium:notices-changed'); };
const turn = ms => {
  clock += ms; wall += ms;
  for (;;) {
    const due = timers.filter(t => t.at <= clock).sort((a, b) => a.at - b.at)[0];
    if (!due) break;
    timers = timers.filter(t => t !== due);
    due.fn();
  }
};
const state = () => ({ strip, row: row.innerHTML, timers: timers.map(t => t.at - clock), fetched });
"""

PLAN = {"database_bytes": 32_000_000_000, "copy_s": 185, "restart_s": 150, "measured": True}


def _running(stage, stage_s=0, since_s=120, size=None, release="v0.3.12"):
    return {"key": "update.running", "domain": "node", "kind": "info", "since": "2026-12-12T19:08:00+00:00",
            "data": {"release": release, "running": "0.3.11", "stage": stage, "stage_s": stage_s,
                     "since_s": since_s, "size": size, "plan": PLAN}}


def _run(script: str) -> dict:
    code = _until("NOTICE_COPY['update.running'] = ", "/* ---------- end of the update under way")
    # The block's own scope, its Date the test's clock
    driver = (PRELUDE + "(function (Date) {\nconst NOTICE_STATES = { update: () => updateWatch.row() };\n" + code
              + script + "\n})(DateStub);\nprocess.stdout.write(JSON.stringify(out));")
    proc = subprocess.run([NODE, "-e", driver], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _text(html):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html or "")).strip()


SINCE = re.compile(r" \(since [^)]+\)")


def test_each_stage_the_node_tells_is_said_while_it_runs():
    out = _run(r"""
for (const [name, stage, size] of [['none', null], ['verify', 'verify'], ['download', 'download', 2.7 * 1024 ** 3],
                                   ['build', 'build'], ['stop', 'stop'], ['finishing', 'finishing']]) {
  snapshot([%(n)s].map(n => ({ ...n, data: { ...n.data, stage, size: size || null } })));
  out[name] = { ...state(), toast: NOTICE_COPY['update.running'](items.get('update.running')) };
}
""" % {"n": json.dumps(_running(None))})
    rows = {name: SINCE.sub("", out[name]["row"]) for name in out}
    assert rows == {
        "none": "Sautium is updating to 0.3.12. Sautium will stop and come back.",
        "verify": "Sautium is updating to 0.3.12. Checking the release's signature. Music plays on.",
        "download": "Sautium is updating to 0.3.12. Downloading the update (up to 2.7 GB). Music plays on.",
        "build": "Sautium is updating to 0.3.12. Building the update on this machine: this can take most of an "
                 "hour. Music plays on.",
        "stop": "Sautium is updating to 0.3.12. Music stops, and Sautium is away for about 6 min: it copies its "
                "database, then starts again.",
        "finishing": "The update is finishing. Sautium is back; the update finishes in a moment.",
    }
    # the row says when it began, in the page's own time of day; the toast, its words alone
    assert SINCE.search(out["verify"]["row"]) and not SINCE.search(out["verify"]["toast"]["title"])
    assert out["download"]["toast"] == {"title": "Sautium is updating to 0.3.12",
                                        "text": "Downloading the update (up to 2.7 GB). Music plays on."}
    # while the node answers: no strip, no timer, no read
    assert all(o["strip"] is None and o["timers"] == [] and o["fetched"] == 0 for o in out.values())


def test_the_update_stays_on_screen_while_the_node_is_away_with_no_read_and_one_timer():
    out = _run(r"""
snapshot([%(stop)s]);
turn(8000);                                   // the stop, then the stream's grace
fire('sautium:link', { up: false });
out.away = state();
out.resolved = resolved.slice();
turn(60000);
out.minute = state();
turn(335000 - 68000 - 2000 + 1);              // the expected length, from the stop's word, runs out
out.over = state();
turn(600000);
out.later = state();
fire('sautium:link', { up: true });           // the stream's own reconnect
out.back = state();
snapshot([]);                                 // its snapshot: the update ended (its outcome is update.result)
out.ended = state();
""" % {"stop": json.dumps(_running("stop", stage_s=2))})
    away = SINCE.sub("", out["away"]["strip"])
    assert away == ("Sautium is updating to 0.3.12. It is away for about 6 min: it copies its database, then "
                    "starts again.")
    assert SINCE.search(out["away"]["strip"])
    # the toast stepped aside for the strip; the row says the same as the strip
    assert out["resolved"] == [["update.running", "2026-12-12T19:08:00+00:00"]]
    assert SINCE.sub("", out["away"]["row"]) == away
    # one timer, at the end of the expected length; nothing redrawn meanwhile, nothing read
    assert out["away"]["timers"] == [335000 - 2000 - 8000]
    assert out["minute"]["strip"] == out["away"]["strip"] and out["minute"]["timers"] == [335000 - 2000 - 68000]
    assert SINCE.sub("", out["over"]["strip"]) == (
        "Sautium is updating to 0.3.12. It was expected back in about 6 min; a change to its database can take "
        "longer. If 0.3.12 does not start, Sautium goes back to 0.3.11 by itself.")
    assert out["over"]["timers"] == [] and out["later"] == out["over"]
    assert all(out[k]["fetched"] == 0 for k in out if k != "resolved")
    assert out["back"]["strip"] is None and out["back"]["timers"] == []
    assert out["ended"]["row"] == ""                          # the row's own words again (hwSoftwareRow)


def test_no_timer_runs_while_the_page_is_hidden_and_it_judges_again_as_it_shows():
    out = _run(r"""
snapshot([%(stop)s]);
fire('sautium:link', { up: false });
document.hidden = true; fire('visibilitychange');
out.hidden = state();
turn(400000);
out.slept = state();
document.hidden = false; fire('visibilitychange');
out.shown = state();
""" % {"stop": json.dumps(_running("stop"))})
    assert out["hidden"]["timers"] == [] and out["slept"]["timers"] == []
    assert "It is away for about 6 min" in out["slept"]["strip"]       # nothing ran while hidden
    assert "expected back in" in out["shown"]["strip"] and out["shown"]["timers"] == []


def test_the_row_is_drawn_only_where_it_is_shown_and_the_timer_is_the_strips():
    """This machine's row has no clock of its own: once the screen has left
    (sautium:route took its row away) nothing draws it, and the one timer
    is the strip's, the page's whole — none while the node answers."""
    out = _run(r"""
snapshot([%(stop)s]);
fire('sautium:link', { up: false });
out.shown = state();
rowShown = false; row.innerHTML = 'left';
turn(400000);
out.left = state();
fire('sautium:link', { up: true });
out.back = state();
""" % {"stop": json.dumps(_running("stop"))})
    assert out["left"]["row"] == "left" and "expected back in" in out["left"]["strip"]
    assert out["back"]["timers"] == [] and out["back"]["strip"] is None


def test_an_agent_that_tells_no_stage_leaves_the_words_the_page_always_had():
    """The update that brings the stages runs on the agent before it, which
    tells none: the row's old words; away, the strip names the update with
    no length it cannot know, and no timer. A page with no update under way
    says the link as before."""
    out = _run(r"""
fire('sautium:link', { up: false });
out.nothing = state();
fire('sautium:link', { up: true });
snapshot([%(none)s]);
out.up = state();
fire('sautium:link', { up: false });
out.away = state();
""" % {"none": json.dumps(_running(None))})
    assert out["nothing"]["strip"] == "Connection to the node lost — reconnecting…"
    assert SINCE.sub("", out["up"]["row"]) == "Sautium is updating to 0.3.12. Sautium will stop and come back."
    assert SINCE.sub("", out["away"]["strip"]) == (
        "Sautium is updating to 0.3.12. This page reconnects by itself when it is back.")
    assert out["away"]["timers"] == []


def test_a_link_lost_during_the_download_keeps_the_toast_and_says_no_length():
    out = _run(r"""
snapshot([%(download)s]);
fire('sautium:link', { up: false });
out.away = state();
out.resolved = resolved.slice();
""" % {"download": json.dumps(_running("download", size=1 << 30))})
    assert out["resolved"] == []
    assert SINCE.sub("", out["away"]["strip"]) == (
        "Sautium is updating to 0.3.12. This page reconnects by itself when it is back.")


def test_a_node_that_refuses_the_page_over_the_two_clocks_is_not_called_lost():
    """PRECHECK-1 B3: the node answers, so neither a lost link nor the length
    of an update is the strip's word — back from it with a clock not yet set,
    a machine refuses every request. Where it is truly away, the link's own
    words again; the link up and the clocks apart (the stream opened before),
    the clocks still."""
    out = _run(r"""
fire('sautium:link', { up: false });
clocksWords = 'The two clocks.'; fire('sautium:clocks');
out.apart = state();
clocksWords = ''; fire('sautium:clocks');
out.gone = state();
snapshot([%(stop)s]);
out.away = state();
clocksWords = 'The two clocks.'; fire('sautium:clocks');
out.back = state();
fire('sautium:link', { up: true });
out.streaming = state();
clocksWords = ''; fire('sautium:clocks');
out.right = state();
""" % {"stop": json.dumps(_running("stop"))})
    assert out["apart"]["strip"] == "The two clocks."
    assert out["gone"]["strip"] == "Connection to the node lost — reconnecting…"
    assert "It is away for about 6 min" in out["away"]["strip"] and len(out["away"]["timers"]) == 1
    assert out["back"]["strip"] == "The two clocks." and out["back"]["timers"] == []
    assert out["streaming"]["strip"] == "The two clocks."
    assert out["right"]["strip"] is None


def test_the_question_says_how_long_sautium_is_away_on_this_node():
    code = PRELUDE + _block("function updateAbout(s) {") + _block("function updateQuestion(release, plan) {")
    driver = code + r"""
process.stdout.write(JSON.stringify({
  measured: updateQuestion('0.3.12', %(plan)s),
  small: updateQuestion('0.3.12', { database_bytes: 600 * 1024 ** 2, copy_s: 12, restart_s: 40, measured: false }),
  none: updateQuestion('0.3.12', null),
}));""" % {"plan": json.dumps(PLAN)}
    proc = subprocess.run([NODE, "-e", driver], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out == {
        "measured": "The update downloads first; music plays on. Then Sautium stops for about 6 min: it copies its "
                    "database (29.8 GB), its way back if 0.3.12 does not start, and starts again on 0.3.12. Music "
                    "stops meanwhile.",
        "small": "The update downloads first; music plays on. Then Sautium stops for under a minute: it copies its "
                 "database (0.6 GB), its way back if 0.3.12 does not start, and starts again on 0.3.12. Music stops "
                 "meanwhile.",
        "none": "Sautium stops for a few minutes and restarts on 0.3.12. Music stops.",
    }
