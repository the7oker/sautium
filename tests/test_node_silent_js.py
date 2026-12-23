"""A request the node does not answer (B-576): the owner's tap in More, the
node stopped, did nothing and said nothing. And a node that answers and
refuses all of a page's requests, the two clocks being too far apart
(PRECHECK-1 B3): said as itself, never as a link lost.

backend/static/auth.js and app-shell.js's own functions under Node, run as
written: the error auth.js throws for a silent node, the one listener that
says it where nobody caught it, and what was drawn ahead of the answer — a
switch, a row, the queue — going back to what the node last said. Skipped
where Node is not.
"""

import json
import re
import shutil
import subprocess

import pytest

from tests.conftest import REPO_ROOT

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")

STATIC = REPO_ROOT / "backend" / "static"
PAGE = REPO_ROOT / "tests" / "dom_page.js"
SHELL = (STATIC / "app-shell.js").read_text(encoding="utf-8")
WORDS = "The node is not answering right now. Try again."


def _between(start: str, end: str) -> str:
    at = SHELL.index(start)
    return SHELL[at:SHELL.index(end, at)]


def _function(head: str) -> str:
    at = SHELL.find(f"\n  function {head}(")
    start = (at if at >= 0 else SHELL.index(f"\n  async function {head}(")) + 1
    return SHELL[start:SHELL.index("\n  }\n", start) + len("\n  }")]


def _method(head: str) -> str:
    """A method of one of the shell's objects, as a function of its own."""
    start = SHELL.index(f"\n    {head} {{\n") + 1
    body = SHELL[start:SHELL.index("\n    },\n", start) + len("\n    }")].strip()
    return body.replace("async ", "async function ", 1) if body.startswith("async ") else f"function {body}"


def _run(driver: str, *args: str, data=None):
    proc = subprocess.run([NODE, "-e", driver, *args], input=json.dumps(data), capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


# -- auth.js: the one error ----------------------------------------------------

AUTH_PAGE = r"""
'use strict';
const fs = require('node:fs'), vm = require('node:vm');
const [shaPath, authPath] = process.argv.slice(-2);
const ORIGIN = 'http://node.test:8800';
const store = new Map([['sautium.device_token', 'page token']]);
const win = new EventTarget();
const g = {
  fetch: (input, init) => node(new URL(String(input), ORIGIN).pathname, init || {}),
  document: { readyState: 'complete', hidden: false, visibilityState: 'visible', getElementById: () => null,
              addEventListener() {}, removeEventListener() {} },
  addEventListener: (...a) => win.addEventListener(...a), removeEventListener() {}, dispatchEvent: e => win.dispatchEvent(e),
  localStorage: { getItem: k => store.get(k) ?? null, setItem: (k, v) => store.set(k, v), removeItem: k => store.delete(k) },
  sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  location: { origin: ORIGIN, hash: '', pathname: '/', search: '', reload() {} }, history: { replaceState() {} },
  crypto: globalThis.crypto, Headers, URL, Response,
  Request: class extends Request { constructor(input, init) { super(new URL(String(input), ORIGIN), init); } },
  TextEncoder, TextDecoder, CustomEvent, Event, DOMException,
  AbortController, setTimeout, clearTimeout, Promise, console: { log() {}, debug() {}, warn() {}, error() {} },
};
g.window = g; g.Sautium = {};
vm.createContext(g);
for (const p of [shaPath, authPath]) vm.runInContext(fs.readFileSync(p, 'utf8'), g);
const how = p => p.then(() => 'answered', e => ({ name: e.name, message: e.message, silent: !!e.nodeSilent, change: !!e.change,
                                                 cause: e.cause ? e.cause.message : null }));
"""

AUTH = AUTH_PAGE + r"""
const asked = [];
function node(path, init) {
  asked.push(path);
  if (init.signal && init.signal.aborted) return Promise.reject(new DOMException('aborted', 'AbortError'));
  return Promise.reject(new TypeError('Failed to fetch'));
}
(async () => {
  const left = new AbortController(); left.abort();
  const out = {
    put: await how(g.fetch('/api/settings/sync', { method: 'PUT', body: '{}' })),
    get: await how(g.fetch('/api/settings/sync')),
    left: await how(g.fetch('/api/settings/sync', { method: 'PUT', body: '{}', signal: left.signal })),
    boxed: await how(g.Sautium.auth.boxed('/api/settings/ai/key', { key: 'k' })),
    status: await how(g.Sautium.auth.status()),
  };
  process.stdout.write(JSON.stringify({ ...out, asked }));
  process.exit(0);
})();
"""


def test_a_request_with_no_answer_is_one_error_in_the_pages_words():
    out = _run(AUTH, str(STATIC / "sha256.js"), str(STATIC / "auth.js"))
    silent = {"name": "NodeSilent", "message": WORDS, "silent": True, "cause": "Failed to fetch"}
    assert out["put"] == {**silent, "change": True}
    assert out["get"] == {**silent, "change": False}
    assert out["status"] == {**silent, "change": False}
    # a change that rides the box asks the node for a key first, past the
    # signing wrapper: a node that does not answer that read is the change's
    assert out["boxed"] == {**silent, "change": True} and "/api/settings/ai/key" not in out["asked"]
    # let go by the page itself: no silence
    assert out["left"]["name"] == "AbortError" and not out["left"]["silent"]


# -- auth.js: a node that answers, and refuses the page over the two clocks ------

CLOCKS = AUTH_PAGE + r"""
// The node judges by its own clock, `apart` seconds from the device's, as the
// door does; the browser may hold a request `hold` seconds before it goes out
let now = 1.8e12, apart = 0, hold = 0, away = false, open = false;
const took = [], told = [];
g.clockNow = () => now;
vm.runInContext('Date.now = () => clockNow()', g);
win.addEventListener('sautium:clocks', () => told.push(g.Sautium.auth.clocksApart()));
async function node(path, init) {
  const ts = Number(new Headers(init.headers).get('X-Sautium-Ts'));
  now += hold * 1000; hold = 0;
  if (away) throw new TypeError('Failed to fetch');
  const old = !open && Math.abs(now / 1000 + apart - ts) > WINDOW;
  took.push([init.method || 'GET', old ? 401 : 200]);
  return new Response('{}', old ? { status: 401, headers: { 'X-Sautium-Auth-Error': 'stale-ts' } } : { status: 200 });
}
const ask = async (method, path = '/api/settings/sync') => {
  took.length = 0; told.length = 0;
  const answer = await g.fetch(path, method ? { method, body: '{}' } : undefined)
    .then(r => r.status, e => [e.name, e.message, !!e.nodeSilent, e.change]);
  return { answer, took: [...took], told: [...told], stands: g.Sautium.auth.clocksApart() };
};
(async () => {
  const out = {};
  apart = 45; out.near = await ask();
  apart = 90; out.read = await ask();
  out.again = await ask();
  out.change = await ask('PUT');
  open = true; out.audio = await ask(null, '/api/player/media/file/7'); open = false;
  away = true; out.gone = await ask('PUT'); away = false;
  apart = -90; out.behind = await ask('PUT');            // the first word of it may be a tap
  hold = 300; out.heldWhileApart = await ask('PUT');     // a tap from before a trip away says nothing new of the clocks
  apart = 0; out.right = await ask();
  hold = 300; out.heldChange = await ask('PUT');
  hold = 300; out.heldRead = await ask();
  process.stdout.write(JSON.stringify(out));
  process.exit(0);
})();
"""


def test_a_page_refused_over_the_two_clocks_says_the_clocks_until_a_request_is_taken():
    door = (REPO_ROOT / "backend" / "auth_hmac.py").read_text(encoding="utf-8")
    window = re.search(r"^REPLAY_WINDOW_SECONDS = (\d+)$", door, re.M).group(1)
    source = (STATIC / "auth.js").read_text(encoding="utf-8")
    assert f"const REPLAY_WINDOW_S = {window};" in source      # the door's own: a request older than it is refused
    out = _run(CLOCKS.replace("WINDOW", window), str(STATIC / "sha256.js"), str(STATIC / "auth.js"))
    words = out["read"]["stands"]
    assert "this device" in words and "the node" in words and "Check the time on both" in words
    assert "not answering" not in words and "lost" not in words

    def refused(change):
        return ["ClocksApart", words, True, change]
    assert out["near"] == {"answer": 200, "took": [["GET", 200]], "told": [], "stands": ""}
    # a read is signed again once; the second refusal is the clocks'
    assert out["read"] == {"answer": refused(False), "took": [["GET", 401]] * 2, "told": [words], "stands": words}
    assert out["again"]["told"] == [] and out["again"]["stands"] == words          # one event as it begins
    # a change is sent once, and answered in the same words
    assert out["change"] == {"answer": refused(True), "took": [["PUT", 401]], "told": [], "stands": words}
    # a path the door lets by unjudged answers all along, and says nothing of the clocks
    assert out["audio"] == {"answer": 200, "took": [["GET", 200]], "told": [], "stands": words}
    prefixes = re.search(r"^WHITELIST_PREFIX = \((.+?)^\)", door, re.M | re.S).group(1)
    assert (re.findall(r'^    "([^"]+)",', prefixes, re.M)
            == json.loads(re.search(r"const OPEN_PATHS = (\[.+?\]);", source).group(1)))
    # the node gone meanwhile: that is what is said then
    assert out["gone"]["answer"] == ["NodeSilent", WORDS, True, True] and out["gone"]["told"] == [""]
    assert out["behind"] == {"answer": refused(True), "took": [["PUT", 401]], "told": [words], "stands": words}
    assert out["heldWhileApart"] == {"answer": 401, "took": [["PUT", 401]], "told": [], "stands": words}
    # it goes by itself with the first request taken
    assert out["right"] == {"answer": 200, "took": [["GET", 200]], "told": [""], "stands": ""}
    # held by the browser past the window: the caller's to say, and no word of the clocks
    assert out["heldChange"] == {"answer": 401, "took": [["PUT", 401]], "told": [], "stands": ""}
    assert out["heldRead"] == {"answer": 200, "took": [["GET", 401], ["GET", 200]], "told": [], "stands": ""}


# -- app-shell.js: who says it, and what goes back ------------------------------

CORE = "\n".join([
    _between("  async function onceInFlight(el, fn) {", "  /* Per-key freshness for refreshers"),
    _function("_paintSwitch"),
    _between("  function cameTooLate(resp) {", "  async function reportPlaybackResult("),
    _between("  window.addEventListener('unhandledrejection'", "  /* The network's lines, Network's first group"),
])

DRIVER = r"""
'use strict';
const { Window } = require(process.argv[process.argv.length - 1]);
const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const window = new Window({ innerWidth: 360, innerHeight: 800 });
const document = window.document;
const console = { debug() {}, warn() {}, error() {}, log: globalThis.console.log };
const escapeHtml = s => String(s ?? ''), escapeProfileHtml = escapeHtml;
const toasts = [];
const notices = { toast: t => toasts.push([t.key, t.title || null, t.text]) };
// what the browser does with a promise nobody caught
let heard = null;
window.addEventListener = (type, fn) => { if (type === 'unhandledrejection') heard = fn; };
process.on('unhandledRejection', reason => heard({ reason }));
class NodeSilent extends Error {
  constructor(change) { super(input.words); this.nodeSilent = true; this.change = change; }
}
// the node: each request takes the next answer; 'gone' is none
const sent = [];
let answers = [];
const fetch = (url, opts = {}) => {
  const change = !!opts.method && opts.method !== 'GET';
  sent.push([opts.method || 'GET', url, opts.body ? JSON.parse(opts.body) : null]);
  const a = answers.length ? answers.shift() : 'gone';
  return new Promise((resolve, reject) => setImmediate(() => (a === 'gone' ? reject(new NodeSilent(change))
    : resolve({ ok: a === 200, status: a, json: async () => ({ detail: 'Refused here.' }), text: async () => '' }))));
};
const settle = async () => { for (let i = 0; i < 12; i++) await new Promise(r => setImmediate(r)); };
const el = (html) => { const d = document.createElement('div'); d.innerHTML = html; document.body.appendChild(d); return d; };
const said = async () => { await settle(); return toasts.splice(0); };
eval(input.code + '\n;(' + input.run + ')()').then(out => { process.stdout.write(JSON.stringify(out)); process.exit(0); },
                                                 e => { globalThis.console.error(e); process.exit(1); });
"""


def _page(run: str, *code: str):
    return _run(DRIVER, str(PAGE), data={"code": "\n".join([CORE, *code]), "run": run, "words": WORDS})


SAID = ["node.silent", None, WORDS]


def test_a_silent_change_or_tap_that_nobody_caught_is_said_and_the_pages_own_reads_are_not():
    out = _page(r"""async () => {
      const b = el('<button></button>').childNodes[0], out = {};
      fetch('/a', { method: 'PUT' }); out.change = await said();
      fetch('/a'); out.read = await said();
      onceInFlight(b, async () => { await fetch('/a'); }); out.tappedRead = await said();
      out.latchGone = !b.dataset.busy;
      serialized('k', () => fetch('/a', { method: 'PUT' })); out.chained = await said();
      (async () => { await onceInFlight(b, () => serialized('k', () => fetch('/a', { method: 'PUT' }))); })(); out.both = await said();
      fetch('/a', { method: 'PUT' }).catch(() => {}); out.caught = await said();
      Promise.reject(new TypeError('a bug')); out.bug = await said();
      out.chainsLeft = _writeChains.size;
      return out;
    }""")
    assert out == {"change": [SAID], "read": [], "tappedRead": [SAID], "latchGone": True, "chained": [SAID],
                   "both": [SAID], "caught": [], "bug": [], "chainsLeft": 0}


def test_a_switch_goes_back_to_what_the_node_last_said():
    """Never to the opposite of the wish: after two quick taps that is the
    wish before it, which the node may have taken or not."""
    out = _page(r"""async () => {
      const taps = async (on, n, node) => {
        const b = el(`<button class="toggle${on ? ' on' : ''}"></button>`).childNodes[0];
        answers = node; sent.length = 0;
        let landed = 0;
        for (let i = 0; i < n; i++) flipSwitch(b, 'k', want => fetch('/s', { method: 'PUT', body: JSON.stringify(want) }),
                                               { landed: () => { landed += 1; } });
        const at = b.classList.contains('on');
        const words = await said();
        return [at, sent.map(s => s[2]), b.classList.contains('on'), b.getAttribute('aria-pressed'), words, landed];
      };
      const out = { taken: await taps(true, 1, [200]), silent: await taps(true, 1, []), refused: await taps(false, 1, [409]),
                    secondLost: await taps(true, 2, [200, 'gone']), firstLost: await taps(true, 2, ['gone', 200]),
                    bothLost: await taps(true, 2, []), thirdLost: await taps(true, 3, [200, 'gone', 'gone']) };
      // its button drawn anew between two taps (HQPlayer's stars, by a search)
      let on = false;
      const star = () => flipSwitch(el('<button></button>').childNodes[0], 'k', () => fetch('/s', { method: 'PUT' }),
                                    { on, id: 'star poly', paint: now => { on = now; } });
      answers = []; star(); star(); out.redrawn = [(await said()).length, on, _flips.size];
      // a tap the browser held past the window
      const b = el('<button class="toggle"></button>').childNodes[0];
      flipSwitch(b, 'k', async () => ({ ok: false, status: 401, headers: { get: () => 'stale-ts' }, json: async () => ({ detail: 'stale timestamp' }) }));
      out.held = [await said(), b.classList.contains('on')];
      return out;
    }""")
    assert out["taken"] == [False, [False], False, "false", [], 1]
    assert out["silent"] == [False, [False], True, "true", [SAID], 0]
    assert out["refused"] == [True, [True], False, "false", [["k", "Not changed", "Refused here."]], 0]
    assert out["secondLost"][:4] == [True, [False, True], False, "false"] and out["secondLost"][4] == [SAID]
    assert out["firstLost"][:4] == [True, [False, True], True, "true"] and out["firstLost"][4] == [SAID]
    assert out["bothLost"][:4] == [True, [False, True], True, "true"] and out["bothLost"][4] == [SAID, SAID]
    assert out["redrawn"] == [2, False, 0]
    (key, title, text), = out["held"][0]
    assert (key, title) == ("k", "Not changed") and "stale" not in text and text.startswith("This browser held it")
    assert out["held"][1] is False
    # off taken, on lost, off lost: off
    assert out["thirdLost"][:4] == [False, [False, True, False], False, "false"]


def test_every_switch_that_flips_at_the_tap_goes_through_the_one_helper():
    assert re.findall(r"classList\.toggle\('on', (?:want|next|!want|!next)\)", SHELL) == []
    assert len(re.findall(r"\bflipSwitch\(", SHELL)) >= 15
    assert "next.catch(" not in _function("serialized")


PHANTOMS = [_function("settingsGroup"), _function("_statCell"),
            _between("  function _phantomEmpty(ph) {", "  async function _fetchPhantoms() {"),
            "const fmtNum = String, fmtBytes = String, noticeState = () => '', demoRuntimeMissingHtml = () => '',"
            " checkProviderAgain = () => {}, loadSeedAgain = () => {}; window.confirmDestructive = async () => true;"]


def test_beyond_your_library_undraws_what_the_node_did_not_hear():
    """Discover new and the places under it, and the removal, which draws its
    Cancel and "Starting…" at the tap."""
    out = _page(r"""async () => {
      const places = Object.fromEntries(PHANTOM_PLACE_GROUPS.flatMap(([, p]) => p.map(([k]) => [k, true])));
      const root = el(`<div data-phantom-block>${_phantomBlockHTML({ enabled: true, radio_streamed: true, places,
        albums: 3, tracks: 30, artists: 2, genres: 1, size_bytes: 10, enrichment: {}, prune: {} })}</div>`);
      _wirePhantoms(root);
      const q = s => root.querySelector(s), on = s => q(s).classList.contains('on');
      const out = {};
      q('[data-action="phantom-toggle"]').click();
      const off = [on('[data-action="phantom-toggle"]'), q('[data-place="assistant"]').disabled];
      out.layer = [off, await said(), on('[data-action="phantom-toggle"]'), q('[data-place="assistant"]').disabled, on('[data-place="assistant"]')];
      q('[data-place="assistant"]').click();
      out.place = [on('[data-place="assistant"]'), await said(), on('[data-place="assistant"]'), q('[data-place="assistant"]').dataset.want];
      // a place's write lost while Discover new was turned off: its wish is back, and it stays off
      answers = ['gone', 200];
      q('[data-place="assistant"]').click(); q('[data-action="phantom-toggle"]').click(); await settle();
      out.placeUnderOff = [on('[data-place="assistant"]'), q('[data-place="assistant"]').dataset.want, q('[data-place="assistant"]').disabled];
      toasts.length = 0; answers = [200]; q('[data-action="phantom-toggle"]').click(); await settle();
      const row = q('[data-phantom-actions]').innerHTML;
      const prune = async (node) => {
        answers = node; q('[data-action="phantom-prune"]').click();
        await Promise.resolve(); await Promise.resolve(); await Promise.resolve();
        const drawn = !!q('[data-progress-for="phantoms"]');
        const words = await said();
        return [drawn, words, q('[data-phantom-actions]').innerHTML === row];
      };
      out.pruneSilent = await prune([]);
      out.pruneRefused = await prune([503]);
      out.pruneRuns = await prune([409]);
      q('[data-action="phantom-cancel"]').click();
      const c = q('[data-action="phantom-cancel"]'), at = [c.disabled, c.textContent];
      out.cancel = [at, await said(), c.disabled, c.textContent];
      return out;
    }""", *PHANTOMS)
    assert out["layer"] == [[False, True], [SAID], True, False, True]
    assert out["place"] == [False, [SAID], True, "1"]
    assert out["placeUnderOff"] == [False, "1", True]
    assert out["pruneSilent"] == [True, [SAID], True]
    assert out["pruneRefused"] == [True, [[None, "Could not start", "Refused here."]], True]
    assert out["pruneRuns"] == [True, [], False]
    assert out["cancel"] == [[True, "Cancelling…"], [SAID], False, "Cancel"]


def test_a_databases_download_never_heard_gives_its_button_back_and_it_still_works():
    out = _page(r"""async () => {
      const root = el('<div data-mb-actions><button data-action="mb-update">Download</button></div><button class="toggle" data-action="mb-auto"></button>');
      _wireDump(root, 'mb');
      const b = root.querySelector('[data-action="mb-update"]');
      b.click();
      const drawn = root.querySelector('[data-mb-actions]').textContent;
      const out = { silent: [drawn, await said(), root.querySelector('[data-action="mb-update"]') === b] };
      answers = [200]; sent.length = 0; b.click(); await settle();
      out.again = [[...sent], root.querySelector('[data-mb-actions]').textContent, toasts.length];
      const auto = root.querySelector('[data-action="mb-auto"]');
      auto.click(); out.auto = [auto.classList.contains('on'), await said(), auto.classList.contains('on')];
      return out;
    }""", _function("_wireDump"), "const DUMP_FAMILIES = { mb: { key: 'musicbrainz' } }, _browserZone = () => 'UTC';")
    assert out["silent"] == ["Starting…", [SAID], True]
    assert out["again"] == [[["POST", "/api/settings/musicbrainz/update", None]], "Starting…", 0]
    assert out["auto"] == [True, [SAID], False]


def test_the_queue_goes_back_unless_the_nodes_own_word_came():
    out = _page(r"""async () => {
      const queue = () => ({ tracks: [1, 2, 3].map(n => ({ track_id: n })), drawn: [],
                             render() { this.drawn.push(this.tracks.map(t => t.track_id).join('')); }, _drawAhead, commitReorder, removeAt });
      const out = {};
      let q = queue(); q.commitReorder(0, 2); out.order = [await said(), q.drawn];
      q = queue(); q.removeAt(2); out.removed = [await said(), q.drawn];
      q = queue(); q.removeAt(2); q.tracks = [{ track_id: 9 }]; out.newer = [await said(), q.tracks.length];
      // two edits out at once: 231, then 321
      const two = async (node) => {
        const q = queue(); answers = node;
        q.commitReorder(0, 2); q.commitReorder(0, 1);
        const words = await said();
        return [words.length, q.tracks.map(t => t.track_id).join('')];
      };
      out.both = await two([]); out.secondLost = await two([200, 'gone']); out.firstLost = await two(['gone', 200]);
      return out;
    }""", _method("async commitReorder(fromIdx, insertIdx)"), _method("async removeAt(index)"),
        _method("_drawAhead(tracks)"))
    assert out == {"order": [[SAID], ["231", "123"]], "removed": [[SAID], ["13", "123"]], "newer": [[SAID], 1],
                   "both": [2, "123"], "secondLost": [1, "231"], "firstLost": [1, "321"]}


def test_what_the_page_sends_by_itself_speaks_nowhere():
    """The searches' and the load's words to the stream, the zone, a notice
    seen, the trail's, a chat read: a node away while a page stands open says
    nothing but the strip."""
    out = _page(r"""async () => {
      const lib = { id: 's', named: new Map([['load', new Set([1])]]), _loadSaid: {}, _loadSeq: 0, _modelsWord: { scope: 'x' },
                    _modelsSaid: {}, _modelsSeq: 0, _sayLoad, _sayZone, _sendModels, _seen, seen, tasks: new Set(['t']) };
      lib._sayLoad(); lib._sayZone(); lib._sendModels(); lib._seen('k', 1); lib.seen('t');
      return [sent.map(s => s[1]), await said()];
    }""", *[_method(m) for m in ("_sayLoad()", "_sayZone()", "_sendModels()", "async _seen(key, since)", "async seen(id)")],
        "const _browserZone = () => 'UTC';")
    assert len(out[0]) == 5 and out[1] == []


def test_the_output_scan_speaks_only_to_a_tap_the_node_did_not_hear():
    out = _page(r"""async () => {
      let out = {};
      _startOutputScan(false); out.opening = await said();
      _startOutputScan(true); out.tapped = await said();
      _outputScan = { running: true };
      _startOutputScan(true); out.running = await said();
      return out;
    }""", "let _outputScan = null;", _function("_startOutputScan"))
    assert out == {"opening": [], "tapped": [SAID], "running": []}


def test_no_word_of_the_page_calls_a_node_silent_that_refuses_over_the_clocks():
    """Every text of ours for a request with no answer gives way to the
    clocks' words while they stand (`unansweredWords`), the transport's among
    them, which had words of its own for the clocks before."""
    fixed = [line.strip() for line in SHELL.splitlines()
             if re.search(r"'[^']*(?:[Tt]he node is not answering|[Tt]he node did not answer|reach the node)[^']*'", line)
             and "unansweredWords(" not in line and "console." not in line]
    # these two are drawn through it further down their function
    assert [line.split(" = ")[0] for line in fixed] == ["let why"] * 2
    assert len(re.findall(r"escapeHtml\(unansweredWords\(why\)\)", SHELL)) == 2
    assert "clocks of this device" not in SHELL
    out = _page(r"""async () => {
      window.Sautium = { auth: { clocksApart: () => apart } };
      let apart = 'The clocks.';
      const res = kind => ({ ok: false, status: 401, headers: { get: () => kind }, json: async () => ({ detail: 'x' }) });
      const out = {};
      await reportPlaybackResult(null, undefined, 'pause'); out.clocks = await said();
      apart = '';
      await reportPlaybackResult(null, undefined, 'pause'); out.silent = await said();
      await reportPlaybackResult(res('stale-ts'), undefined, 'pause'); out.held = await said();
      return out;
    }""", _function("unansweredWords"), "const TRANSPORT_WORDS = { pause: 'Pause' };", _function("reportPlaybackResult"))
    assert out["clocks"] == [["player.error", "Playback unavailable", "The clocks."]]
    assert out["silent"][0][2].startswith("The node is not answering right now.")
    assert out["held"][0][:2] == ["player.stale", "Pause came too late"] and "clock" not in out["held"][0][2]
