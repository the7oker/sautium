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
import re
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
const window = { Sautium: {} };
let _outputRowWords = null;
const _outputForgets = new Map();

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
// -- a Forget's row, held in the place it had at its × ---------------------------
const speaker = { udn: 'uuid:speaker', name: 'Speaker', location: 'http://192.0.2.41:49152/d.xml', answering: true };
const kitchen = { udn: 'uuid:kitchen', name: 'Kitchen', location: 'http://192.0.2.42:49152/d.xml', answering: true };
_outputForgets.set('uuid:speaker', { udn: 'uuid:speaker', name: 'Speaker <2>', drawn: '<i>as drawn</i>', at: 1,
                                     state: 'asking' });
// asked, the node still listing it: its own row is not drawn, the question is in its place
out.held = { asked: outputs([phone(true), speaker, kitchen], [], last) };
// sent, and the node's word read before the answer: the place is held all the same
_outputForgets.get('uuid:speaker').state = 'sending';
out.held.sending = outputs([phone(true), kitchen], [], last);
_outputForgets.get('uuid:speaker').state = 'forgotten';
out.held.forgotten = outputs([phone(true), kitchen], [], last);
_outputForgets.get('uuid:speaker').output = true;
out.held.wasOutput = outputs([phone(true), kitchen], [], last);
// the only renderer, forgotten: its place, not the empty list's words
_outputForgets.get('uuid:speaker').at = 0;
out.held.alone = outputs([], [], last);
_outputForgets.clear();
// -- no device of the machine's own, by what the node is --------------------------
const native = kind => { window.Sautium.console = kind && { kind }; return outputs([], [], last); };
out.native = Object.fromEntries(['agent', 'linux', 'by_hand', 'launcher', 'launcher_copy', null].map(k => [k, native(k)]));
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
        _function("noNativeOutputWords()"),
        _function("_renderOutputs(data)"),
        _function("_rendererRow(r)"),
        _function("_heldRendererRow(held)"),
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
    """A Forget or a renderer kept at a pick — on this page or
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
const _outputForgets = new Map();
let _outputRenderers = new Map([['uuid:phone', { udn: 'uuid:phone', name: 'Phone <1>' }]]);
// the drawn read: taken before the Forget, listing it
let _outputListRead = { boot: 'b', listed: 3 };
const calls = [], toasts = [], answers = [];
let redraws = 0;
const _redrawRendererRow = () => { redraws += 1; };
const notices = { toast: t => toasts.push(t) };
globalThis.fetch = async (url, init) => {
  calls.push({ url, body: JSON.parse(init.body) });
  const [ok, body] = answers.shift();
  return { ok, json: async () => body };
};
%(code)s
%(again)s
const row = { dataset: { udn: 'uuid:phone' }, innerHTML: '<i>as drawn</i>' };
const root = { querySelectorAll: () => [{}, row] };
const tick = () => new Promise(r => setImmediate(r));
(async () => {
  const out = {};
  let flow = _forgetRenderer(root, row);
  const held = _outputForgets.get('uuid:phone');
  out.asked = { state: held.state, at: held.at, name: held.name, drawn: held.drawn, calls: calls.length };
  // Forget, refused: said, asked again
  answers.push([false, { detail: 'refused here' }]);
  held.answer(true);
  await tick(); await tick();
  out.refused = { state: held.state, toast: toasts[0], asked: typeof held.answer };
  // Forget again: forgotten, its place held with what the node answered
  answers.push([true, { ok: true, removed: true, output: true, boot: 'b', listed: 4 }]);
  held.answer(true);
  await flow;
  out.forgotten = { state: held.state, output: held.output, boot: held.boot, listed: held.listed,
                    kept: _outputForgets.get('uuid:phone') === held, calls: calls.slice(), redraws };
  // Cancel: no Forget, the row its own again
  _outputForgets.clear();
  flow = _forgetRenderer(root, row);
  _outputForgets.get('uuid:phone').answer(false);
  await flow;
  out.cancelled = { held: _outputForgets.size, calls: calls.length };
  // the screen left with the question up (its `left`): nothing sent, nothing held
  flow = _forgetRenderer(root, row);
  for (const h of _outputForgets.values()) if (h.answer) h.answer(false);
  _outputForgets.clear();
  await flow;
  out.left = { held: _outputForgets.size, calls: calls.length };
  // the screen left while the Forget is out: done, and held nowhere
  flow = _forgetRenderer(root, row);
  answers.push([true, { ok: true, removed: false, output: false, boot: 'b', listed: 4 }]);
  _outputForgets.get('uuid:phone').answer(true);
  _outputForgets.clear();
  await flow;
  out.leftSending = { held: _outputForgets.size, calls: calls.length };
  // a read after the Forget already lists it again (a pick on another page)
  // while the Forget was out: at its answer the row is its own again; a read
  // of another boot (the node restarted under the page) is no such word
  for (const read of [{ boot: 'b', listed: 5 }, { boot: 'c', listed: 0 }]) {
    _outputListRead = read;
    flow = _forgetRenderer(root, row);
    answers.push([true, { ok: true, removed: true, output: false, boot: 'b', listed: 5 }]);
    _outputForgets.get('uuid:phone').answer(true);
    await flow;
    out.listedAgain = (out.listedAgain || []).concat(_outputForgets.size);
  }
  process.stdout.write(JSON.stringify(out));
})();
"""


def test_forget_asks_and_sends_only_at_its_answer():
    """The × asks, in its row's place: nothing is sent until a tap answers
    Forget. A refusal is said in words and
    asks again. Forgotten, the row is held with the change the node answered
    (its place stays until a read at or past it lists the renderer again);
    Cancel, or the screen left, sends nothing and holds nothing. A read
    after the Forget that lists the renderer, drawn while it was out, gives
    the row back at its answer."""
    start = SHELL.index("\n  async function _forgetRenderer(root, row) {\n") + 1
    code = SHELL[start:SHELL.index("\n  }\n", start) + len("\n  }")]
    again = _function("_listedAgain(held)")
    proc = subprocess.run([NODE, "-e", _FORGET % {"code": code, "again": again}],
                          capture_output=True, timeout=30)
    assert proc.returncode == 0, proc.stderr.decode()
    said = json.loads(proc.stdout)
    assert said["asked"] == {"state": "asking", "at": 1, "name": "Phone <1>", "drawn": "<i>as drawn</i>",
                             "calls": 0}
    refused = said["refused"]
    assert (refused["state"], refused["asked"]) == ("asking", "function")
    toast = refused["toast"]
    assert (toast["kind"], toast["key"], toast["title"]) == ("error", "output.forget.uuid:phone",
                                                             "Renderer not forgotten")
    assert "refused here" in toast["text"]
    forgotten = said["forgotten"]
    assert forgotten["calls"] == [{"url": "/api/player/outputs/dlna/remove", "body": {"udn": "uuid:phone"}}] * 2
    assert (forgotten["state"], forgotten["output"], forgotten["boot"], forgotten["listed"],
            forgotten["kept"]) == ("forgotten", True, "b", 4, True)
    assert forgotten["redraws"] >= 4
    assert said["cancelled"] == {"held": 0, "calls": 2}
    assert said["left"] == {"held": 0, "calls": 2}
    assert said["leftSending"] == {"held": 0, "calls": 3}
    assert said["listedAgain"] == [0, 1]


def test_a_forgets_row_holds_its_place_whatever_the_read_lists(out):
    """Asked, sent or forgotten, the row is drawn where it was at its × —
    the node's own row of it not drawn, a read without it no gap: the chat
    row's confirm bar over it (the same classes, Cancel last, where the ×
    was), a question that names no device; disabled while the Forget is
    out; forgotten, still, with no button and nothing to pick. Never the
    empty list's words in its place."""
    held = out["held"]
    asked = held["asked"]
    assert asked.count('data-dlna-row') == 3
    assert asked.index('data-udn="uuid:phone"') < asked.index('data-held-udn="uuid:speaker"') \
        < asked.index('data-udn="uuid:kitchen"')
    assert 'data-udn="uuid:speaker"' not in asked
    assert '<div class="output-held-under" inert><i>as drawn</i></div>' in asked
    bar = asked[asked.index('<div class="ai-confirm-bar">'):]
    bar = bar[:bar.index("</div>")]
    chat = SHELL[SHELL.index('<div class="ai-confirm-bar">', SHELL.index("confirmDeleteRow(row, session) {")):]
    chat = chat[:chat.index("</div>")]
    shape = lambda markup: re.findall(r'<(span|button)[^>]*class="([^"]+)"', markup)
    assert shape(bar) == shape(chat) == [("span", "ai-confirm-ask"), ("button", "ai-confirm-btn is-danger"),
                                         ("button", "ai-confirm-btn")]
    assert '<span class="ai-confirm-ask">Forget this device?</span>' in bar and "Speaker" not in bar
    assert bar.index('data-forget-answer="yes"') < bar.index('data-forget-answer="no"')
    assert " disabled" not in bar
    sending = held["sending"]
    assert sending.index('data-udn="uuid:phone"') < sending.index('data-held-udn="uuid:speaker"') \
        < sending.index('data-udn="uuid:kitchen"')
    assert sending.count("data-forget-answer") == 2 and sending.count("disabled>") == 2
    forgotten = held["forgotten"]
    assert forgotten.index('data-udn="uuid:phone"') < forgotten.index('data-held-udn="uuid:speaker"') \
        < forgotten.index('data-udn="uuid:kitchen"')
    still = forgotten[forgotten.index('data-held-udn="uuid:speaker"'):forgotten.index('data-udn="uuid:kitchen"')]
    assert "data-forget-answer" not in still and "select-renderer" not in still.split("inert>")[0]
    assert "Forgotten — Rescan or add it by address" in still
    assert "Forgotten — choose another output" in held["wasOutput"]
    assert 'data-held-udn="uuid:speaker"' in held["alone"] and 'data-scan-empty="dlna"' not in held["alone"]


def test_the_machines_own_devices_are_said_missing_by_what_the_node_is(out):
    """A Linux node was sent to "the launcher", which is Windows' and macOS's
    alone (B-703)."""
    plays = ("This node runs in Docker and has no sound output of its own: "
             "it plays through HQPlayer, a DLNA player or this browser.")
    said = {kind: re.search(r"CoreAudio</span>\s*</div>\s*<div class=\"row-stack-sub\">([^<]*)</div>", html)[1]
            for kind, html in out["native"].items()}
    here = "No audio device was found on this machine."
    assert said == {"agent": plays, "linux": plays, "launcher": here, "launcher_copy": here, "null": here,
                    "by_hand": plays + " On Windows and macOS the Sautium launcher plays to the machine's own devices."}
