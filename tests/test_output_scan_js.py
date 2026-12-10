"""The Output picker's scan under Node (OUTPUT-SCAN-1, B-222): app-shell.js's
own `_takeOutputScan`, `_drawOutputScan`, `_outputEmptyWords` and
`_renderOutputs`, run as written against the states the node says
(routers/player.py scan_said).

- While a scan runs, whoever started it, the picker says so: a line and a bar
  of the addresses asked of the total, the Rescan button busy — redrawn in
  place, the block written once and the list never repainted under it.
- Its end reads the list again, once, and says what it looked through, when,
  and what answered; where nothing answered, or a device the node knows did
  not, why a device is often missed.
- A renderer or a registered HQPlayer the last scan did not reach is listed,
  dimmed, "not answering now".
- The newest state wins by (boot, seq): an older one heard late is no news.

Skipped where Node is not.
"""

import json
import shutil
import subprocess

import pytest

from tests.conftest import REPO_ROOT

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")

SHELL = (REPO_ROOT / "backend" / "static" / "app-shell.js").read_text(encoding="utf-8")


def _function(head: str) -> str:
    start = SHELL.index(f"\n  function {head} {{\n") + 1
    return SHELL[start:SHELL.index("\n  }\n", start) + len("\n  }")]


def _const(name: str) -> str:
    start = SHELL.index(f"\n  const {name} = ") + 1
    return SHELL[start:SHELL.index(";\n", start) + 1]


_DRIVER = r"""
'use strict';
const escapeProfileHtml = s => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;');
const SETTINGS_ICONS = { check: '', rightCh: '', gear: '' };
const notices = { toast() {} };
let repaints = 0;
// renderOutputSettings as far as the scan is concerned: by default counted;
// in `emulate` it reads the node's answer (`getAnswers`, in turn) as the real
// one does and draws the block again from it on a fresh root
let emulate = false;
const getAnswers = [];
const renderOutputSettings = () => {
  repaints += 1;
  if (!emulate) return;
  const scan = getAnswers.shift();
  _takeOutputScan(scan);
  _outputListScan = scan.last ? scan.last.id : null;
  _drawOutputScan(lastRoot = picker(false, []));
};
let lastRoot = null;
let _outputScan = null, _outputListScan = null, _outputListListed = null;

// The picker's root as _drawOutputScan reads it: the scan's block (its line
// and bar made when markup names them), the Rescan button, the empty rows
function element(extra = {}) {
  const classes = new Set();
  return Object.assign({
    dataset: {}, style: {}, textContent: '',
    classList: { toggle: (c, on) => (on ? classes.add(c) : classes.delete(c)), contains: c => classes.has(c) },
  }, extra);
}
function block() {
  const b = element();
  b.writes = 0;
  b.kids = {};
  Object.defineProperty(b, 'innerHTML', {
    set(html) {
      b.writes += 1;
      b.html = html;
      b.kids = {};
      if (html.includes('data-scan-line')) b.kids['[data-scan-line]'] = element();
      if (html.includes('data-scan-bar')) {
        const fill = element();
        b.kids['[data-scan-bar]'] = element({ querySelector: () => fill, fill });
      }
    },
    get() { return b.html; },
  });
  b.querySelector = sel => b.kids[sel] || null;
  return b;
}
function picker(quiet, empties, kept = []) {
  const b = block();
  b.dataset.quiet = quiet ? '1' : '0';
  const btn = element({ disabled: false, textContent: 'Rescan network' });
  const rows = empties.map(kind => element({ dataset: { scanEmpty: kind } }));
  // the dots of renderers the node keeps, no word of them yet: each in its row
  const dots = kept.map(udn => {
    const row = element();
    return element({ dataset: { kept: udn }, innerHTML: '', row, closest: () => row });
  });
  return {
    block: b, btn, rows, dots,
    querySelector: sel => sel === '[data-output-scan]' ? b
      : sel === '[data-action="refresh-outputs"]' ? btn : null,
    querySelectorAll: sel => sel === '[data-scan-empty]' ? rows : sel === '[data-scan-unknown]' ? dots : [],
  };
}
%(code)s

const view = root => ({
  state: root.block.dataset.state, writes: root.block.writes,
  line: root.block.kids['[data-scan-line]'] ? root.block.kids['[data-scan-line]'].textContent : null,
  bar: root.block.kids['[data-scan-bar]'] ? {
    indeterminate: root.block.kids['[data-scan-bar]'].classList.contains('indeterminate'),
    width: root.block.kids['[data-scan-bar]'].fill.style.width } : null,
  html: root.block.html || '', busy: root.btn.disabled, button: root.btn.textContent,
  empty: root.rows.map(r => r.textContent), repaints,
});
const run = (id, phase, asked, total, answered) => ({ id, phase, asked, total, answered,
  subnets: ['192.0.2.0/24'], peers: 2, started_at: '2026-12-01T12:00:00+00:00' });
const ended = (id, renderers, hqplayers, failed = false) => ({ id, started_at: '2026-12-01T12:00:00+00:00',
  ended_at: '2026-12-01T12:00:12+00:00', subnets: ['192.0.2.0/24'], peers: 2, asked: 256,
  renderers: failed ? null : renderers, hqplayers: failed ? null : hqplayers, failed });

const out = {};
// -- a scan another page started, heard step by step -------------------------
let root = picker(false, ['dlna', 'hqp']);
_outputListScan = 3;
_takeOutputScan({ boot: 'b', seq: 10, running: null, last: ended(3, 1, 0) });
_drawOutputScan(root);
out.before = view(root);
const steps = [run(4, 'listening', 0, null, 0), run(4, 'asking', 0, 256, 0), run(4, 'asking', 128, 256, 1),
               run(4, 'asking', 256, 256, 1), run(4, 'reading', 256, 256, 1)];
out.steps = steps.map((r, i) => { _takeOutputScan({ boot: 'b', seq: 11 + i, running: r, last: ended(3, 1, 0) });
                                  _drawOutputScan(root); return view(root); });
// an older state heard late is no news; another boot's is
out.stale = _takeOutputScan({ boot: 'b', seq: 12, running: run(4, 'asking', 9, 256, 0), last: null });
out.restarted = _takeOutputScan({ boot: 'c', seq: 1, running: null, last: null });
_outputScan = null;
// its end: the list is read again, once
_takeOutputScan({ boot: 'b', seq: 20, running: null, last: ended(4, 0, 0) });
_drawOutputScan(root);
out.end = view(root);
// ... and drawn from that reading: nothing answered, said with why
_outputListScan = 4;
root = picker(true, ['dlna', 'hqp']);
_drawOutputScan(root);
out.none = view(root);
// a known renderer did not answer, one other did
root = picker(true, []);
_outputScan = { boot: 'b', seq: 21, running: null, last: ended(4, 1, 0) };
_drawOutputScan(root);
out.quiet = view(root);
// everything known answered
root = picker(false, []);
_drawOutputScan(root);
out.answered = view(root);
// a scan that failed
_outputListScan = 5;
_outputScan = { boot: 'b', seq: 22, running: null, last: ended(5, 0, 0, true) };
root = picker(false, ['dlna']);
_drawOutputScan(root);
out.failed = view(root);

// -- the list's rows, by what the node says of each ------------------------------
// -- the end converges: a read older than a word heard reads again, once ----------
repaints = 0;
emulate = true;
_outputScan = { boot: 'b', seq: 50, running: run(9, 'reading', 256, 256, 0), last: ended(8, 0, 0) };
_outputListScan = 8;
root = picker(false, []);
getAnswers.push({ boot: 'b', seq: 51, running: run(9, 'reading', 256, 256, 0), last: ended(8, 0, 0) },
                { boot: 'b', seq: 52, running: null, last: ended(9, 1, 0) });
_takeOutputScan({ boot: 'b', seq: 52, running: null, last: ended(9, 1, 0) });
_drawOutputScan(root);
out.converged = { repaints, left: getAnswers.length, list: _outputListScan, view: view(lastRoot) };
emulate = false;
// -- the kept renderers' reach, told while the scan runs, drawn in place --------
repaints = 0;
const looking = { ...run(10, 'asking', 40, 256, 0), kept: null };
const looked = { ...run(10, 'asking', 41, 256, 0),
                 kept: { answered: ['uuid:speaker'], asked: ['uuid:phone', 'uuid:speaker'] } };
_outputScan = { boot: 'b', seq: 60, running: looking, last: ended(9, 1, 0) };
_outputListScan = 9;
// the third kept since the look asked (added by address mid-scan)
root = picker(false, [], ['uuid:speaker', 'uuid:phone', 'uuid:added']);
_drawOutputScan(root);
const dots = () => root.dots.map(d => ({ html: d.innerHTML, quiet: d.row.classList.contains('is-quiet') }));
const beforeLook = dots();
_takeOutputScan({ boot: 'b', seq: 61, running: looked, last: ended(9, 1, 0) });
_drawOutputScan(root);
_takeOutputScan({ boot: 'b', seq: 62, running: { ...looked, asked: 80 }, last: ended(9, 1, 0) });
_drawOutputScan(root);
out.look = { beforeLook, after: dots(), repaints, line: view(root).line };
// -- a change of the kept renderers, on this page or another: one read ------------
repaints = 0;
_takeOutputScan({ boot: 'b', seq: 63, running: null, last: ended(10, 1, 0), listed: 1 });
_outputListScan = 10;
_drawOutputScan(root);
_takeOutputScan({ boot: 'b', seq: 64, running: null, last: ended(10, 1, 0), listed: 1 });
_drawOutputScan(root);
out.listed = { repaints, listed: _outputListListed };

const outputs = (renderers, hqplayers, scan, active = { type: 'hqplayer' }) => _renderOutputs({
  active, scan,
  outputs: [{ type: 'hqplayer', hqplayers }, { type: 'dlna', available: true, renderers }, { type: 'browser' }] });
const hqp = (answering, seen = false) => ({ host: '192.0.2.7', port: 4321, label: 'HQPlayer Embedded',
  known: true, seen, control: seen ? true : null, answering, configured: false, endpoint_id: 7 });
const phone = answering => ({ udn: 'uuid:phone', name: 'Phone', location: 'http://192.0.2.40:49152/d.xml',
  model: 'BubbleUPnP', answering });
const last = { boot: 'b', seq: 30, running: null, last: ended(6, 1, 0) };
out.rows = {
  asleep: outputs([phone(false)], [hqp(false)], last),
  awake: outputs([phone(true)], [hqp(true, true)], last),
  unknown: (_outputScan = null, outputs([], [hqp(null)], { boot: 'b', seq: 1, running: run(1, 'listening', 0, null, 0), last: null })),
  unknownBefore: (_outputScan = null, outputs([], [hqp(null)], { boot: 'b', seq: 1, running: null, last: null })),
  unknownFailed: (_outputScan = null, outputs([], [hqp(null)], { boot: 'b', seq: 1, running: null, last: ended(5, 0, 0, true) })),
  selectedAsleep: outputs([phone(true)], [{ ...hqp(false), configured: true }], last),
  selectedHere: outputs([], [{ ...hqp(false), configured: true, here: true }], last),
  selectedSeen: outputs([], [{ ...hqp(true, true), configured: true }], last),
  selectedUnscanned: (_outputScan = null, outputs([], [{ ...hqp(null), configured: true }],
                                                  { boot: 'b', seq: 1, running: null, last: null })),
  none: outputs([], [], { boot: 'b', seq: 31, running: null, last: ended(7, 0, 0) }),
  phoneAsleep: outputs([phone(false)], [], last),
  phoneAwake: outputs([phone(true)], [], last),
  phoneLooking: (_outputScan = null, outputs([{ ...phone(null), pinned: true }], [],
                                             { boot: 'b', seq: 1, running: run(1, 'listening', 0, null, 0), last: null })),
  running: outputs([], [], { boot: 'b', seq: 32, running: run(8, 'asking', 3, 256, 0), last: null }),
};
process.stdout.write(JSON.stringify(out));
"""


@pytest.fixture(scope="module")
def out() -> dict:
    code = "\n".join([
        _function("_takeOutputScan(scan)"),
        _const("_plural"),
        _function("_hqpDot(state)"),
        _function("_scanCovered(s)"),
        _function("_outputEmptyWords(kind, scan)"),
        _function("_drawOutputScan(root)"),
        _function("_renderOutputs(data)"),
        _function("settingsGroup({ label = '', rows = '', card = '', line = '', buttons = '', extra = '', attrs = '', cardAttrs = '' } = {})"),
    ])
    proc = subprocess.run([NODE, "-e", _DRIVER % {"code": code}], capture_output=True, timeout=30)
    assert proc.returncode == 0, proc.stderr.decode()
    return json.loads(proc.stdout)


def test_a_scan_under_way_is_drawn_in_place_with_its_count(out):
    listening, asking, half, full, reading = out["steps"]
    assert (listening["line"], listening["bar"]["indeterminate"]) == (
        "Listening for players on the network…", True)
    assert (asking["line"], asking["bar"]) == ("Asked 0 of 256 addresses", {"indeterminate": False, "width": "0%"})
    assert (half["line"], half["bar"]["width"]) == ("Asked 128 of 256 addresses · 1 answered", "50%")
    assert full["bar"]["width"] == "100%"
    assert (reading["line"], reading["bar"]["indeterminate"]) == ("Reading the devices that answered…", True)
    # the block written once as the scan started, every step after it in place;
    # the list under it never read again while it runs
    assert {s["writes"] for s in out["steps"]} == {out["before"]["writes"] + 1}
    assert {s["repaints"] for s in out["steps"]} == {0}
    assert all(s["busy"] and s["button"] == "Scanning…" for s in out["steps"])
    assert {tuple(s["empty"]) for s in out["steps"]} == {("None so far — the scan is still looking.",) * 2}


def test_only_the_newest_state_is_drawn(out):
    assert out["stale"] is False
    assert out["restarted"] is True


def test_the_end_reads_the_list_again_once(out):
    assert out["end"]["repaints"] == 1


def test_a_read_older_than_a_word_heard_reads_again_and_then_rests(out):
    """The node's answer read while the scan's end was on its way says the
    scan before it: the list is read once more, and the second read — as new
    as the word — ends it, the button free."""
    c = out["converged"]
    assert (c["repaints"], c["left"], c["list"]) == (2, 0, 9)
    assert not c["view"]["busy"] and "— 1 renderer answered." in c["view"]["html"]


def test_the_end_says_what_it_looked_through_and_why_a_device_is_missed(out):
    none = out["none"]
    assert not none["busy"] and none["button"] == "Rescan network"
    assert "Looked through 192.0.2.0/24 and 2 tailnet devices at " in none["html"]
    assert "— nothing answered." in none["html"]
    assert "A player that sleeps does not answer" in none["html"]
    assert none["empty"][0] == "None answered this scan."
    assert none["empty"][1].startswith("None answered this scan — HQPlayer answers with")
    assert "— 1 renderer answered." in out["quiet"]["html"]
    assert "A player that sleeps does not answer" in out["quiet"]["html"]
    assert "— 1 renderer answered." in out["answered"]["html"]
    assert "sleeps" not in out["answered"]["html"]
    assert "did not finish" in out["failed"]["html"] and "sleeps" not in out["failed"]["html"]
    assert out["failed"]["empty"][0].startswith("No renderers found yet")


def test_a_device_the_last_scan_did_not_reach_is_listed_dimmed(out):
    rows = out["rows"]
    assert rows["asleep"].count("is-quiet") == 2
    assert rows["asleep"].count("Not answering now") == 2
    assert 'data-quiet="1"' in rows["asleep"]
    assert "is-quiet" not in rows["awake"] and 'data-quiet="0"' in rows["awake"]
    assert "not answering now" not in rows["awake"].lower()
    # a known box no scan has reached or missed is looked for — while one runs,
    # and before any has ended (opening the picker starts one) — and "Offline"
    # once one ended without a word of it
    assert "checking…" in rows["unknown"] and "is-quiet" not in rows["unknown"]
    assert "data-scan-unknown" in rows["unknown"]
    assert "checking…" in rows["unknownBefore"]
    assert "Offline" in rows["unknownFailed"] and "checking…" not in rows["unknownFailed"]
    # the selected HQPlayer is asked live: the scan's miss alone says no "why"
    assert 'data-quiet="0"' in rows["selectedAsleep"] and 'data-asleep="1"' in rows["selectedAsleep"]
    assert 'data-quiet="1"' in rows["none"]
    assert "None answered this scan." in rows["none"]
    assert "None so far — the scan is still looking." in rows["running"]


def test_a_renderer_row_says_whether_it_answers_as_an_hqplayer_row_does(out):
    """B-369: a renderer the node keeps is listed with its state — online,
    not answering now (a phone with its app closed: dimmed, no error), or
    looked for while no word of it has come — and "pinned" is no word of its
    row: every renderer played to is kept."""
    rows = out["rows"]
    assert "status-dot green" in rows["phoneAwake"] and "Online" in rows["phoneAwake"]
    assert "is-quiet" not in rows["phoneAwake"]
    assert "status-dot dim" in rows["phoneAsleep"] and "Not answering now" in rows["phoneAsleep"]
    assert "is-quiet" in rows["phoneAsleep"] and 'data-quiet="1"' in rows["phoneAsleep"]
    assert "checking…" in rows["phoneLooking"] and "data-scan-unknown" in rows["phoneLooking"]
    assert 'data-kept="uuid:phone"' in rows["phoneLooking"]
    assert "is-quiet" not in rows["phoneLooking"]
    assert "pinned" not in rows["phoneLooking"]
    assert "192.0.2.40 · BubbleUPnP" in rows["phoneAwake"]


def test_the_kept_renderers_reach_is_drawn_in_place_while_the_scan_runs(out):
    """The look at the kept renderers, told mid-scan, redraws their dots in
    place — the one that answered Online, the other dimmed, not answering
    now — and reads nothing: the list is not repainted under the scan."""
    look = out["look"]
    assert {d["quiet"] for d in look["beforeLook"]} == {False}
    assert all("checking…" in d["html"] for d in look["beforeLook"])
    speaker, phone, added = look["after"]
    assert "Online" in speaker["html"] and not speaker["quiet"]
    assert "Not answering now" in phone["html"] and phone["quiet"]
    assert "checking…" in added["html"] and not added["quiet"]
    assert look["repaints"] == 0
    assert look["line"] == "Asked 80 of 256 addresses"


def test_a_change_of_the_kept_renderers_reads_the_list_once(out):
    """A Forget, its Undo or a renderer kept at a pick — on this page or
    another — is told (`listed`), and the picker reads its list once."""
    assert out["listed"] == {"repaints": 1, "listed": 1}


def test_the_saved_address_nothing_answers_at_is_said_plainly(out):
    """B-362: the HQPlayer driven, at an address nothing answers at — one
    that went with the network it was on, or a box that is off — says so on
    its row, with what to do: drawn hidden, the live check alone shows it
    (a box on a tailnet no scan reaches may answer all the same). Never for
    this computer's row (its line is the host's word), nor a row not
    chosen."""
    rows = out["rows"]
    said = ("Nothing answers at 192.0.2.7: HQPlayer is off there, or this is no longer its address. "
            "If it moved, choose it where the scan finds it, or add it by address.")
    for case in ("selectedAsleep", "selectedSeen", "selectedUnscanned"):
        assert rows[case].count("<div class=\"row-stack-sub\" data-hqp-gone hidden>") == 1, case
        assert said in rows[case], case
    for case in ("asleep", "selectedHere"):
        assert "data-hqp-gone" not in rows[case], case


_LIVE_CHECK = r"""
'use strict';
const SETTINGS_ICONS = {};
const el = { dataset: { seen: '0', asleep: '1' }, innerHTML: '', closest: () => ({ classList: { toggle() {} } }) };
const gone = { hidden: true };
const root = { querySelector: sel => ({ '[data-hqp-dot]': el, '[data-hqp-gone]': gone }[sel] || null) };
%(code)s
(async () => {
  const seen = [];
  // each case after one that shows the line: a case that hides it hides it
  for (const [connected, scanSees, ok] of [[false, '0', true], [true, '0', true], [false, '0', true],
                                           [false, '1', true], [false, '0', true], [false, '0', false]]) {
    globalThis.fetch = async () => ({ ok, json: async () => ({ connected }) });
    el.dataset.seen = scanSees;
    await _refreshOutputHqpDot(root);
    seen.push(gone.hidden);
  }
  process.stdout.write(JSON.stringify(seen));
})();
"""


def test_the_live_check_shows_the_line_only_where_nothing_answers():
    """The link answers: no line. Nothing answers: the line. The scan sees
    HQPlayer at that address while the link does not answer yet: the address
    is its own, the line would say otherwise — none. The node not answering
    the check itself (a phone off the Wi-Fi): no word on HQPlayer — none."""
    start = SHELL.index("\n  async function _refreshOutputHqpDot(root) {\n") + 1
    code = SHELL[start:SHELL.index("\n  }\n", start) + len("\n  }")]
    proc = subprocess.run([NODE, "-e", _LIVE_CHECK % {"code": code}], capture_output=True, timeout=30)
    assert proc.returncode == 0, proc.stderr.decode()
    assert json.loads(proc.stdout) == [False, True, False, True, False, True]


_FORGET = r"""
'use strict';
const escapeProfileHtml = s => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;');
const calls = [], toasts = [], reads = [];
const renderOutputSettings = (root, how) => reads.push(how);
const notices = { toast: t => toasts.push(t) };
const answers = [];
globalThis.fetch = async (url, init) => {
  calls.push({ url, body: JSON.parse(init.body) });
  const [ok, body] = answers.shift();
  return { ok, json: async () => body };
};
%(code)s
(async () => {
  const kept = { udn: 'uuid:phone', name: 'Phone <1>', location: 'http://192.0.2.40:49152/d.xml',
                 locations: ['http://192.0.2.40:49152/d.xml'] };
  answers.push([true, { ok: true, removed: true, renderer: kept, pinned: true, chosen: false }],
               [true, { ok: true }]);
  await _forgetRenderer('uuid:phone');
  const forgot = { calls: calls.slice(), reads: reads.slice(), toast: { ...toasts[0], action: toasts[0].action.label } };
  await toasts[0].action.run();
  const undone = { calls: calls.slice(1), reads: reads.slice(1) };
  answers.push([false, { detail: 'refused here' }]);
  await _forgetRenderer('uuid:gone');
  // an Undo the node refuses (a 422's detail is a list): said in words
  answers.push([true, { ok: true, removed: true, renderer: kept, pinned: true, chosen: true, output: true }],
               [false, { detail: [{ loc: ['body'], msg: 'bad' }] }]);
  await _forgetRenderer('uuid:phone');
  const chosen = toasts[2].text;
  await toasts[2].action.run();
  // forgotten already (another page's Forget): said, not silent
  answers.push([true, { ok: true, removed: false, renderer: null, pinned: false, chosen: false, output: false }]);
  await _forgetRenderer('uuid:phone');
  process.stdout.write(JSON.stringify({ forgot, undone, refused: toasts[1], chosen,
                                        undoRefused: toasts[3], already: toasts[4], reads }));
})();
"""


def test_forget_takes_the_row_at_once_and_its_toast_offers_undo():
    """A Forget is done at the tap, no dialog — nothing is lost that its
    Undo cannot give back — and starts no scan; the toast
    names the renderer and its Undo puts back what the Forget answered it
    took; the list is read again on the node's word (`listed`), never by
    the Forget or its Undo. A refusal is said in words, never swallowed, and
    so is a renderer already gone."""
    start = SHELL.index("\n  async function _forgetRenderer(udn) {\n") + 1
    code = SHELL[start:SHELL.index("\n  }\n", start) + len("\n  }")]
    proc = subprocess.run([NODE, "-e", _FORGET % {"code": code}], capture_output=True, timeout=30)
    assert proc.returncode == 0, proc.stderr.decode()
    said = json.loads(proc.stdout)
    forgot, undone = said["forgot"], said["undone"]
    assert forgot["calls"] == [{"url": "/api/player/outputs/dlna/remove", "body": {"udn": "uuid:phone"}}]
    assert forgot["reads"] == []
    toast = forgot["toast"]
    assert toast["action"] == "Undo" and toast["kind"] == "info"
    assert toast["key"] == "output.forget.uuid:phone"
    assert "Phone &lt;1>" in toast["title"] and "audio output" not in toast["text"]
    (restore,) = undone["calls"]
    assert restore["url"] == "/api/player/outputs/dlna/restore"
    assert restore["body"] == {"renderer": {"udn": "uuid:phone", "name": "Phone <1>",
                                            "location": "http://192.0.2.40:49152/d.xml",
                                            "locations": ["http://192.0.2.40:49152/d.xml"]},
                               "pinned": True, "chosen": False}
    refused = said["refused"]
    assert refused["kind"] == "error" and "refused here" in refused["text"]
    assert refused["key"] == "output.forget.uuid:gone"
    assert "It was the audio output" in said["chosen"]
    undo_refused = said["undoRefused"]
    assert undo_refused["kind"] == "error" and "not put back" in undo_refused["title"]
    assert undo_refused["text"] == "Could not put it back."
    assert said["already"]["title"] == "Already forgotten"
    assert said["reads"] == []
