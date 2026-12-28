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

from playback.base import SlotPlays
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
  process.stdout.write(JSON.stringify({ ...out, asked }), () => process.exit(0));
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
  process.stdout.write(JSON.stringify(out), () => process.exit(0));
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


# -- auth.js: a link that died without a word -----------------------------------

DEAD_LINK = AUTH_PAGE.replace("AbortController, setTimeout, clearTimeout,", "AbortController, ...clock.page,", 1).replace(
    "const store = new Map(", r"""// the page's time, moved by hand
const clock = { now: 1.8e12, timers: [] };
clock.page = {
  setTimeout: (fn, ms = 0) => { const t = { at: clock.now + ms, fn }; clock.timers.push(t); return t; },
  clearTimeout: t => { clock.timers = clock.timers.filter(x => x !== t); },
  Date: class extends Date { constructor(...a) { super(...(a.length ? a : [clock.now])); } static now() { return clock.now; } },
};
const settle = async () => { for (let i = 0; i < 8; i++) await new Promise(r => setImmediate(r)); };
async function pass(seconds) {
  const end = clock.now + seconds * 1000;
  for (await settle(); ; await settle()) {
    const due = clock.timers.filter(t => t.at <= end).sort((a, b) => a.at - b.at)[0];
    if (!due) break;
    clock.now = due.at; clock.page.clearTimeout(due); due.fn();
  }
  clock.now = end;
}
const store = new Map(""", 1) + r"""
const T0 = clock.now, at = () => Math.round((clock.now - T0) / 1000);
const asked = [];                     // each request: when, and how it ends
let link = 'alive', slow = 0, stream = null, reached = 0;
const streams = {};                   // the stream open at each address, `stream` the page's own
win.addEventListener('sautium:reached', () => { reached += 1; });
function node(path, init) {
  const entry = { path, at: at(), end: null };
  asked.push(entry);
  return new Promise((resolve, reject) => {
    const answer = () => {
      if (entry.end) return;
      entry.end = `answered ${at()}`;
      if (!/events|channel/.test(path)) { resolve(new Response('{}')); return; }
      let mine;
      const body = new ReadableStream({ start(c) { mine = streams[path] = c; } });
      stream = streams['/api/events'];
      init.signal.addEventListener('abort', () => { try { mine.error(new DOMException('aborted', 'AbortError')); } catch (_) {} });
      resolve(new Response(body, { status: 200 }));
    };
    if (init.signal) init.signal.addEventListener('abort', () => {
      if (entry.end) return;
      entry.end = `given up ${at()}`;
      reject(new DOMException('aborted', 'AbortError'));
    });
    if (link === 'refuses') { entry.end = 'refused'; reject(new TypeError('Failed to fetch')); }
    else if (link === 'alive') { if (slow) clock.page.setTimeout(answer, slow * 1000); else answer(); }
  });
}
const byte = () => stream.enqueue(new TextEncoder().encode(': keepalive\n\n'));
const openings = () => asked.filter(r => r.path === '/api/events').map(r => [r.at, r.end]);
(async () => {
  const out = {};
  await SCENARIO(out);
  process.stdout.write(JSON.stringify(out), () => process.exit(0));
})();
"""


def _on_a_clock(scenario: str) -> dict:
    return _run(DEAD_LINK.replace("SCENARIO", f"({scenario})", 1), str(STATIC / "sha256.js"), str(STATIC / "auth.js"))


def test_a_stream_whose_opening_is_never_answered_is_opened_again():
    """The link dies without a word: after 45 s of silence the page finds it
    out and opens the stream anew, and that request is swallowed as well. Its
    opening has a bound, so the page keeps trying, a little later each time,
    and is back at its first try after the link is."""
    out = _on_a_clock(r"""async out => {
      g.sseStream('/api/events', () => {}, () => {});
      await settle();
      link = 'dead';
      await pass(110);
      out.dead = openings();
      link = 'alive';
      await pass(40);
      out.back = openings().slice(3);
      out.reached = reached;
    }""")
    assert out["dead"] == [[0, "answered 0"], [46, "given up 61"], [62, "given up 92"], [94, None]]
    assert out["back"] == [[94, "given up 124"], [128, "answered 128"]]
    assert out["reached"] == 1


def test_a_slow_link_is_given_the_time_it_needs():
    """An opening answered after 16 s, on a phone's worst link, is not given
    up for ever: the second one has 30 s, and so has the next while they take
    that long; a link that is quick again goes back to the first bound."""
    out = _on_a_clock(r"""async out => {
      slow = 16;
      g.sseStream('/api/events', () => {}, () => {});
      await pass(40);
      stream.close(); slow = 25;                       // the node restarts, the link slower still
      await pass(30);
      stream.close(); slow = 1;
      await pass(10);
      stream.close(); slow = 16;
      await pass(17);
      out.openings = openings();
    }""")
    assert out["openings"] == [[0, "given up 15"], [16, "answered 32"], [41, "answered 66"], [71, "answered 72"],
                               [81, "given up 96"], [97, None]]


def test_the_reads_held_on_a_dead_link_end_with_it_and_a_change_does_not():
    """They hold the few connections the browser opens to a node, the
    stream's among them. Each ends as one the node did not answer; what the
    node may be doing is left to the browser."""
    out = _on_a_clock(r"""async out => {
      g.sseStream('/api/events', () => {}, () => {});
      await settle();
      link = 'dead';
      const ends = {};
      const left = new AbortController();
      how(g.fetch('/api/home/recommendations')).then(e => { ends.read = [at(), e.name, e.change]; });
      how(g.fetch('/api/left', { signal: left.signal })).then(e => { ends.left = [at(), e.name]; });
      how(g.fetch('/api/settings/sync', { method: 'PUT', body: '{}' })).then(e => { ends.change = [at(), e.name]; });
      await pass(5);
      left.abort(); await settle();                    // the screen that asked was closed: no silence of the node's
      out.after5 = { ...ends };
      await pass(45);
      out.after50 = ends;
    }""")
    assert out["after5"] == {"left": [5, "AbortError"]}
    assert out["after50"] == {"left": [5, "AbortError"], "read": [45, "NodeSilent", False]}


def test_one_dead_stream_ends_no_read_of_a_link_that_lives():
    """The browser output's channel dies in silence while the page's own
    stream lives: a search under way is the node's to answer, and is."""
    out = _on_a_clock(r"""async out => {
      g.sseStream('/api/player/browser/channel', () => {}, () => {});
      await settle();                                  // and no byte ever comes on it
      g.sseStream('/api/events', () => {}, () => {});
      await settle();
      for (let i = 0; i < 2; i++) { await pass(18); byte(); }
      slow = 8;
      await pass(4);
      let search = null;
      how(g.fetch('/api/discovery/search')).then(e => { search = [at(), e]; });
      await pass(4);
      byte();
      await pass(8);
      out.search = search; out.channels = asked.filter(r => r.path.endsWith('/channel')).length;
    }""")
    assert out == {"search": [48, "answered"], "channels": 2}


def test_an_answer_that_breaks_off_in_its_body_is_one_the_node_did_not_give():
    """The headers came, then the Wi-Fi went: the screen says the node does
    not answer, and the node's next sign tells it to ask again. A body that is
    no JSON is another matter."""
    out = _on_a_clock(r"""async out => {
      g.sseStream('/api/events', () => {}, () => {});
      await settle();
      const _node = node;
      const cut = new Response(new ReadableStream({ pull(c) { c.error(new TypeError('network error')); } }));
      const odd = new Response('<html>');
      node = path => Promise.resolve(path === '/api/cut' ? cut : odd);
      out.cut = await how(g.fetch('/api/cut').then(r => r.text()));
      out.before = reached;
      byte(); await settle();
      out.after = reached;
      out.odd = (await how(g.fetch('/api/odd').then(r => r.json()))).name;
      byte(); await settle();
      out.oddAfter = reached;
    }""")
    assert (out["cut"]["name"], out["cut"]["silent"], out["cut"]["change"]) == ("NodeSilent", True, False)
    assert (out["before"], out["after"]) == (0, 1)
    assert (out["odd"], out["oddAfter"]) == ("SyntaxError", 1)


def test_the_nodes_return_is_said_at_its_first_sign_a_byte_of_a_stream_too():
    """The stream stayed open while a read was refused (a front restarted): no
    new connection comes, so the next byte on it is what tells a screen that
    said "reconnecting…" to ask again. Once."""
    out = _on_a_clock(r"""async out => {
      g.sseStream('/api/events', () => {}, () => {});
      await settle();
      byte(); await settle();
      out.nothingWasLost = reached;
      link = 'refuses';
      out.read = (await how(g.fetch('/api/home/recommendations'))).name;
      out.before = reached;
      byte(); await settle(); byte(); await settle();
      out.after = reached; out.openings = openings().length;
    }""")
    assert out == {"nothingWasLost": 0, "read": "NodeSilent", "before": 0, "after": 1, "openings": 1}


# -- app-shell.js: who says it, and what goes back ------------------------------

CORE = "\n".join([
    _function("httpError"), _function("unreachableCopy"), _function("unansweredWords"), _function("refusalWords"),
    _between("  async function onceInFlight(el, fn) {", "  /* Per-key freshness for refreshers"),
    _function("_paintSwitch"),
    _between("  function cameTooLate(resp) {", "  async function reportPlaybackResult("),
    _between("  window.addEventListener('unhandledrejection'", "  /* The network's lines, Network's first group"),
])

DRIVER = r"""
'use strict';
const { Window, Ev } = require(process.argv[process.argv.length - 1]);
const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const window = new Window({ innerWidth: 360, innerHeight: 800 });
window.Sautium = { auth: { clocksApart: () => null } };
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
// the node: each request takes the next answer, a status or [status, its detail]; 'gone' is none
const sent = [];
let answers = [];
const fetch = (url, opts = {}) => {
  const change = !!opts.method && opts.method !== 'GET';
  sent.push([opts.method || 'GET', url, opts.body ? JSON.parse(opts.body) : null]);
  const [a, detail = 'Refused here.'] = [answers.length ? answers.shift() : 'gone'].flat();
  return new Promise((resolve, reject) => setImmediate(() => (a === 'gone' ? reject(new NodeSilent(change))
    : resolve({ ok: a === 200, status: a, json: async () => ({ detail }), text: async () => '{}' }))));
};
const settle = async () => { for (let i = 0; i < 12; i++) await new Promise(r => setImmediate(r)); };
const el = (html) => { const d = document.createElement('div'); d.innerHTML = html; document.body.appendChild(d); return d; };
const said = async () => { await settle(); return toasts.splice(0); };
eval(input.code + '\n;(' + input.run + ')()').then(out => process.stdout.write(JSON.stringify(out), () => process.exit(0)),
                                                 e => { globalThis.console.error(e); process.exit(1); });
"""


def _page(run: str, *code: str, **data):
    return _run(DRIVER, str(PAGE), data={"code": "\n".join([CORE, *code]), "run": run, "words": WORDS, **data})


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


def test_the_page_under_the_sign_in_is_no_error_of_the_nodes():
    """Behind the first dialog of a new node the page said "The node answered
    with an error (HTTP 401)" (B-703)."""
    out = _page(r"""async () => {
      const words = status => unreachableCopy(httpError({ status }), 'Not found.');
      const out = [401, 404, 500].map(words);
      window.Sautium.auth.clocksApart = () => 'The clocks are apart.';
      return [...out, words(401)];
    }""")
    assert out == ["This browser is not signed in.", "Not found.", "The node answered with an error (HTTP 500).",
                   "The clocks are apart."]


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
      const cancel = async (node) => { answers = node; c.click(); return [await said(), c.disabled, c.textContent]; };
      out.cancelRefused = await cancel([500]);
      out.cancelOver = await cancel([409]);
      return out;
    }""", *PHANTOMS)
    assert out["layer"] == [[False, True], [SAID], True, False, True]
    assert out["place"] == [False, [SAID], True, "1"]
    assert out["placeUnderOff"] == [False, "1", True]
    assert out["pruneSilent"] == [True, [SAID], True]
    assert out["pruneRefused"] == [True, [["phantom.prune", "Could not start", "Refused here."]], True]
    assert out["pruneRuns"] == [True, [], False]
    assert out["cancel"] == [[True, "Cancelling…"], [SAID], False, "Cancel"]
    assert out["cancelRefused"] == [[["phantom.prune", "Not stopped", "Refused here."]], False, "Cancel"]
    # nothing runs any more: the removal's own end draws the block again
    assert out["cancelOver"] == [[], False, "Cancel"]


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


DUMP_BLOCK = [_between("  const DUMP_FAMILIES = {", "\n  };\n") + "\n  };", _function("_dumpFailed"), _function("_dumpCancelHTML"),
              _function("_dumpStopped"), _function("_dumpBlockHTML"),
              _function("_wireDump"),
              _between("  let _dumpStreamCtrl = null;", "\n  /* This machine's Hardware group"),
              "const _browserZone = () => 'UTC', _dumpWindowHTML = () => '', _dumpCheckHTML = () => '', _wireDumpWindow = () => {},"
              " fmtNum = String, fmtCompact = String, fmtBytes = String, fmtRelative = String, parseHash = () => 'more/databases';"
              " let wake = null; const libraryWake = { on: f => { wake = f; return { abort() {} }; } };"
              " let dumps = null; const _fetchDumps = async () => dumps;"]


@pytest.mark.parametrize("order", ["answer first", "word first"])
def test_a_databases_download_the_node_refuses_says_why_where_it_was_pressed(order):
    """No room on the disk: the node keeps the reason with the databases,
    sends the Library's word and answers 507 (dump_job.start). The page drew
    its button again and said nothing."""
    out = _page(r"""async () => {
      const block = u => ({ loaded: false, auto_update: false, update: u, size: { catalogue: {} } });
      const state = u => ({ musicbrainz: block(u), window: {} });
      dumps = state({ running: false, progress: '', error: null });
      const root = el(`<div data-mb-block>${_dumpBlockHTML('mb', dumps.musicbrainz, {})}</div><div data-dump-window></div>`);
      _wireDump(root, 'mb'); _subscribeDumpStream(root);
      const q = s => root.querySelector(s), row = () => q('[data-mb-actions]').textContent.replace(/\s+/g, ' ').trim();
      const out = { before: row() };
      answers = [507];
      q('[data-action="mb-update"]').click(); await Promise.resolve();
      out.pressed = row();
      dumps = state({ running: false, progress: 'Failed: no room', error: 'no room' });
      if (ORDER === 'word first') { await wake(); await settle(); } else { await settle(); await wake(); }
      out.after = [row(), await said()];
      const kept = q('[data-action="mb-update"]');
      await wake();
      out.drawnOnce = q('[data-action="mb-update"]') === kept;
      // pressed again, and taken
      answers = [200]; kept.click(); await settle();
      dumps = state({ running: true, progress: 'Downloading…', error: null }); await wake();
      out.taken = [row(), await said()];
      return out;
    }""".replace("ORDER", repr(order)), *DUMP_BLOCK)
    assert out == {"before": "Download", "pressed": "Starting…", "drawnOnce": True, "taken": ["Downloading…", []],
                   "after": ["Failed: no room Download", [["dump.update", "Could not start", "Refused here."]]]}


def test_a_download_is_cancelled_from_its_row_and_its_kept_part_deleted_alone():
    """Nothing in the row stopped a download of 25 GB (B-667)."""
    out = _page(r"""async () => {
      const asked = [];
      let yes = false;
      window.confirmDestructive = async d => { asked.push([d.title, d.confirmText]); return yes; };
      const block = (u, d) => ({ loaded: true, auto_update: true, kept_bytes: 0, update: u, size: {}, catalogue: {}, ...d });
      const state = (u, d) => ({ musicbrainz: block({ running: true, progress: 'Downloading… 4%', error: null, ...u }, d), window: {} });
      dumps = state({ stops: 'download' });
      const root = el(`<div data-mb-block>${_dumpBlockHTML('mb', dumps.musicbrainz, {})}</div><div data-dump-window></div>`);
      _wireDump(root, 'mb'); _subscribeDumpStream(root);
      const q = s => root.querySelector(s), b = () => q('[data-action="mb-cancel"]');
      const press = async node => { answers = node; b().click(); return [b().textContent, b().disabled, await said(), b().textContent, b().disabled]; };
      const out = { silent: await press([]), refused: await press([503]), late: await press([409]) };
      const first = b();
      dumps = state({ stops: 'download', progress: 'Downloading… 5%' }); await wake();
      out.kept = b() === first;                                 // a tick draws no button under the finger
      dumps = state({ stops: 'loading' }); await wake();
      sent.length = 0;
      out.loading = [await press([200]), [...sent]];
      dumps = state({ stops: 'loading', cancelling: true }); await wake();
      out.cancelling = [b().textContent, b().disabled];
      dumps = state({ stops: null, progress: 'Matching artist and album names…' }); await wake();
      out.over = !b();
      dumps = state({ running: false, progress: '' }, { stopped: true, kept_bytes: 26 }); await wake();
      const del = q('[data-action="mb-kept-delete"]'), row = q('[data-mb-block]').textContent.replace(/\s+/g, ' ');
      out.stopped = [!b(), row.includes('26 is kept: Update goes on from there, or starts again'), row.includes('Kept download26 · Delete')];
      sent.length = 0; answers = [200]; del.click(); await settle(); out.no = [[...sent], drawn];
      yes = true; answers = [409]; del.click(); out.busy = [await said(), drawn];
      sent.length = 0; answers = [200]; del.click(); out.gone = [await said(), [...sent], drawn];
      await wake();
      out.same = q('[data-action="mb-kept-delete"]') === del;
      dumps = state({ running: false, progress: '' }, { stopped: true }); await wake();      // deleted on another page
      out.elsewhere = [!q('[data-action="mb-kept-delete"]'), q('[data-mb-block]').textContent.includes('Update starts it again')];
      // pressed again over a kept part: it is the job's from its first word on
      dumps = state({ running: false, progress: '' }, { kept_bytes: 26 }); await wake();
      root.innerHTML = `<div data-mb-block>${_dumpBlockHTML('mb', dumps.musicbrainz, {})}</div><div data-dump-window></div>`;
      _wireDump(root, 'mb');
      const offered = !!q('[data-action="mb-kept-delete"]');
      answers = [200]; q('[data-action="mb-update"]').click(); await settle();
      dumps = state({ stops: 'download', progress: 'Downloading… 1%' }, { kept_bytes: 26 }); await wake();
      const line = q('[data-progress-for="mb"]');
      await wake();
      out.used = [offered, !q('[data-action="mb-kept-delete"]'), !q('[data-mb-block]').textContent.includes('Kept download'),
                  line.textContent, q('[data-progress-for="mb"]') === line];
      return [out, asked];
    }""", *DUMP_BLOCK, "let drawn = 0; const render = () => { drawn += 1; };", _function("escapeProfileHtml"))
    out, asked = out
    was = ["Cancelling…", True]
    assert out["silent"] == [*was, [SAID], "Cancel download", False]
    assert out["refused"] == [*was, [["dump.cancel", "Not cancelled", "Refused here."]], "Cancel download", False]
    assert out["late"][:3] == [*was, []]                        # it ended as they pressed: its end draws the block
    assert out["kept"] is out["over"] is True
    assert out["loading"] == [[*was, [], *was], [["POST", "/api/settings/musicbrainz/cancel", None]]]
    assert out["cancelling"] == was and out["stopped"] == [True, True, True]
    assert out["same"] and out["elsewhere"] == [True, True]
    assert out["used"] == [True, True, True, "Downloading… 1%", True]
    assert out["no"] == [[], 0] and out["busy"] == [[["dump.delete", "Not deleted", "Refused here."]], 0]
    assert out["gone"] == [[], [["POST", "/api/settings/musicbrainz/kept/delete", None]], 1]
    assert asked == [["Delete the kept download?", "Delete"]] * 3


def test_a_queue_edit_the_node_refuses_is_said_unless_the_queue_itself_says_it():
    """A queue that moved meanwhile is read again and drawn."""
    out = _page(r"""async () => {
      window.fetchPlaylist = () => { reads += 1; };
      let reads = 0;
      const edit = async (node, how) => {
        const q = { tracks: [1, 2, 3].map(n => ({ track_id: n })), list: {}, render() {}, _drawAhead, commitReorder, removeAt };
        answers = [node]; reads = 0; how(q);
        return [await said(), q.tracks.map(t => t.track_id).join(''), reads];
      };
      const order = q => q.commitReorder(0, 2), gone = q => q.removeAt(2);
      return [await edit(503, order), await edit(409, order), await edit(500, order), await edit(200, order),
              await edit(503, gone), await edit(409, gone), await edit(500, gone), await edit(200, gone),
              await edit([409, input.plays], gone)];
    }""", _method("async commitReorder(fromIdx, insertIdx)"), _method("async removeAt(index)"), _method("_drawAhead(tracks)"),
                plays={"reason": "playing", "message": str(SlotPlays())})
    order, gone = ["queue.edit", "Order not changed", "Refused here."], ["queue.edit", "Not removed", "Refused here."]
    plays = ["queue.edit", "Not removed", "This track is playing. Next skips it."]
    assert out == [[[order], "123", 1], [[], "123", 1], [[order], "123", 1], [[], "231", 1],
                   [[gone], "123", 1], [[], "123", 1], [[gone], "123", 1], [[], "13", 1],
                   [[plays], "123", 1]]


def test_the_row_of_the_track_that_plays_comes_back_where_it_stood():
    """The list a row shorter, one scrolled to its end moves by a row; a
    refusal put the row back and left the list where the shorter one ended."""
    out = _page(r"""async () => {
      const ROW = 60, SEEN = 120, rows = [1, 2, 3, 4].map(n => ({ track_id: n }));
      const refused = async (scroll, meanwhile = () => {}) => {
        const q = { tracks: rows, list: { scrollTop: scroll }, _drawAhead, removeAt,
                    render() { this.list.scrollTop = Math.min(this.list.scrollTop, this.tracks.length * ROW - SEEN); } };
        answers = [[409, input.plays]]; q.removeAt(4);
        const ahead = q.list.scrollTop;
        meanwhile(q.list);
        await said();
        return [ahead, q.list.scrollTop, q.tracks === rows];
      };
      window.fetchPlaylist = () => {};
      return [await refused(120), await refused(20), await refused(120, list => { list.scrollTop = 10; })];
    }""", _method("async removeAt(index)"), _method("_drawAhead(tracks)"),
                plays={"reason": "playing", "message": str(SlotPlays())})
    assert out == [[60, 120, True], [20, 20, True], [60, 10, True]]


def test_a_wish_from_the_registry_the_node_refuses_says_why():
    out = _page(r"""async () => {
      const root = el('<button data-registry-want="7">+ Want</button>'), opts = {}, b = root.childNodes[0];
      WIRE
      const press = async (node) => { answers = node; b.click(); return [b.textContent, await said(), b.textContent, b.disabled]; };
      return [await press([404]), await press([]), await press([200])];
    }""".replace("WIRE", _between("    root.querySelectorAll('[data-registry-want]')", "    root.querySelectorAll('[data-target-variant]')")),
                "const renderGearAdvisor = () => {};")
    assert out == [["Queued…", [["gear.want", "Not added", "Refused here."]], "+ Want", False],
                   ["Queued…", [SAID], "+ Want", False], ["Queued…", [], "Queued…", True]]


def test_a_friend_a_history_and_a_backup_say_the_nodes_refusal():
    """A friend's sheet closed as if he were deleted, Sync and Stop did
    nothing. A friend the node holds no more is what Delete asked for."""
    out = _page(r"""async () => {
      window.confirmDestructive = async () => true;
      const out = {};
      for (const [how, node] of [['refused', 503], ['gone', 404], ['taken', 200]]) {
        const overlay = el('<button data-act="delete">Delete</button>');
        let closed = 0, changed = 0;
        const close = () => { closed += 1; }, onChanged = () => { changed += 1; };
        const friend = { id: 7 }, isMaster = false, name = 'Ann';
        FRIEND
        answers = [node]; overlay.querySelector('[data-act="delete"]').click();
        out[how] = [await said(), closed, changed];
      }
      const holder = el('');
      _paintHistory(holder, { api: '/api/h' }, 'before', 'me');
      answers = [503]; holder.querySelector('button').click(); out.sync = [await said(), holder.textContent];
      const start = el(''), stop = el('<button>Stop</button>').childNodes[0], painted = [], paint = d => painted.push(d);
      BACKUP
      answers = [503]; stop.click(); out.stop = [await said(), painted.length];
      answers = [200]; stop.click(); out.stopped = [await said(), painted.length];
      return out;
    }""".replace("FRIEND", _between("""    overlay.querySelector('[data-act="delete"]')""", "\n  }\n\n  const TOKEN_EXPIRY_PRESETS"))
         .replace("BACKUP", _between("    stop.addEventListener('click', () => onceInFlight(stop, async () => {\n      const r = await fetch('/api/backup/cancel'", "    keep.addEventListener(")),
                _function("_paintHistory"), "const escapeProfileHtml = String, _historyHTML = (src, h) => `<button data-action=\"hist-sync\">${h}</button>`;")
    assert out == {"refused": [[["friend.delete", "Not deleted", "Refused here."]], 0, 0],
                   "gone": [[], 1, 1], "taken": [[], 1, 1],
                   "sync": [[["history.sync", "Not started", "Refused here."]], "before"],
                   "stop": [[["backup.cancel", "Not stopped", "Refused here."]], 0], "stopped": [[], 1]}


def test_a_change_whose_answer_was_lost_is_never_said_undone():
    """The answer may be lost on its way back, the thing done: the title names
    the thing and the text says it may have happened. A refusal keeps the
    title that says what did not (B-593)."""
    out = _page(r"""async () => {
      const out = {}, rows = el('<i class="request-row" data-request-id="7"><b data-request-add></b><b data-request-dismiss></b></i>');
      const reqList = rows, reqItems = [{ id: 7, username: 'Ann' }], acted = new Map();
      const paintRequests = () => {}, refreshFriends = () => {};
      REQUESTS
      window.Sautium.auth.boxed = async () => {
        const r = await fetch('/api/p2p/email/send-code', { method: 'POST' });
        return { ok: false, error: (await r.json()).detail };
      };
      const row = { dataset: { udn: 'u' }, innerHTML: '' }, root = { querySelectorAll: () => [row] };
      const forget = () => {
        const flow = _forgetRenderer(root, row);
        const held = _outputForgets.get('u'); held.answer(true);
        return flow;
      };
      const tell = async (name, node, run) => {
        answers = [...node]; run(); out[name] = (await said()).map(t => t.slice(1));
      };
      for (const [how, node] of [['lost', []], ['refused', [503]]]) {
        await tell(how + ' bench', node, () => runHqpBenchmark({}, null, null, { asked: true }));
        await tell(how + ' setting', node, () => postHqpChange('/api/hqplayer/config', {}));
        await tell(how + ' photo', node, () => photoAct('a', 'automatic'));
        await tell(how + ' seed', node, () => _loadSeed());
        await tell(how + ' code', node, () => _openEmailVerifyFlow());
        await tell(how + ' add', node, () => rows.querySelector('[data-request-add]').click());
        await tell(how + ' dismiss', node, () => rows.querySelector('[data-request-dismiss]').click());
        await tell(how + ' renderer', node, forget);
        _outputForgets.clear();
      }
      // the one tap of a disk: a refusal is given back, a silence is the common toast's
      let given;
      answers = [503]; given = await addLibraryFolder('/music');
      addLibraryFolder('/music'); out.folder = [given, await said()];
      return out;
    }""".replace("REQUESTS", _between("    reqList.addEventListener('click', e => {", "    refreshFriends();\n    refreshRequests();")),
                _function("unansweredChange"), _function("runHqpBenchmark"), _function("postHqpChange"),
                _function("photoRefused"), _function("photoAct"), _function("_loadSeed"),
                _function("_openEmailVerifyFlow"), _function("_forgetRenderer"), _function("addLibraryFolder"),
                "const HQP_OWN_LIST_GOES = '', fmtAbout = String, _outputForgets = new Map(), _outputRenderers = new Map();"
                "const _redrawRendererRow = () => {}, _listedAgain = () => false;")
    may = "The node is not answering right now. It may have %s all the same."
    assert {k[5:]: v for k, v in out.items() if k.startswith("lost ")} == {
        "bench": [["Benchmark", may % "started the benchmark"]],
        "setting": [["HQPlayer settings", may % "changed the setting"]],
        "photo": [["Artist photo", may % "changed the photo"]],
        "seed": [["The curated albums", may % "loaded them"]],
        "code": [["Verification code", may % "sent the code"]],
        "add": [["Friend request", may % "added Ann back"]],
        "dismiss": [["Friend request", may % "dismissed the request"]],
        "renderer": [["Audio output", may % "forgotten the renderer"]]}
    assert {k[8:]: v for k, v in out.items() if k.startswith("refused ")} == {
        "bench": [["The benchmark did not start", "Refused here."]],
        "setting": [["HQPlayer did not take the change", "Refused here."]],
        "photo": [["Photo not changed", "Refused here."]],
        "seed": [["The curated albums could not be loaded", "Refused here."]],
        "code": [["Verification code not sent", "Refused here."]],
        "add": [["Not added back", "The node did not take it. Try again."]],
        "dismiss": [["Not dismissed", "The node did not take it. Try again."]],
        "renderer": [["Renderer not forgotten", "Refused here."]]}
    assert out["folder"] == ["Refused here.", [SAID]]


def test_no_press_throws_the_nodes_answer_away():
    """Read from the source, the three ways it was done: a change sent as a
    statement, its answer looked at by nobody; one whose answer is looked at
    when it is a yes, and no line for the no; one given back to a caller that
    looks at none. The ones left stop something or mark what was seen: they
    have no refusal of their own, and the page reads the node's state after
    them, or the node sends it."""
    sent = r"fetch\((?P<to>[^;]*?)method: '(?:POST|PUT|PATCH|DELETE)'[^;]*?"
    address = lambda pattern: [re.match(r"['`]([^'`]*)", m["to"])[1] for m in re.finditer(pattern, SHELL, re.M)]
    dropped = address(r"(?:^ *|[;{)] )await " + sent)
    # `if (r.ok) return …;` goes on to the refusal
    yes_alone = address(r"const (?P<r>\w+) = await " + sent
                        + r"\);\n *if \((?P=r)\.ok\b(?!\) return\b)[^\n{]*;\n(?! *else\b)")
    handed_back = address(r"'[\w-]+': (?:async )?\([^)]*\) => " + sent)
    assert dropped == ["/api/player/radio/stop", "/api/p2p/friends/${fid}/messages/read",
                       "/api/settings/library/scan/cancel", "/api/settings/library/enrich/cancel"]
    assert yes_alone == ["/api/settings/guidance/${id}/seen"]
    assert handed_back == ["/api/settings/library/hqp-sync/cancel", "/api/hqplayer/benchmark/cancel"]


def test_the_queue_goes_back_unless_the_nodes_own_word_came():
    out = _page(r"""async () => {
      const queue = () => ({ tracks: [1, 2, 3].map(n => ({ track_id: n })), list: {}, drawn: [],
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


DETAIL_PAGES = {
    "renderArtist": ("/api/artists/a1", "Artist not found."), "renderAlbum": ("/api/albums/a1", "Album not found."),
    "renderReleaseGroup": ("/api/release-groups/a1", "Release group not found."),
    "renderSession": ("/api/home/listening-history/a1", "Session not found."),
    "renderGenre": ("/api/genres/a1", "Genre not found.")}


def _reading(name: str) -> str:
    """A detail page's reading of its payload as written — up to what it does
    with one that could not be read; a payload that was is counted."""
    page = _function(name)
    if name == "renderAlbum":
        at = page.index("    let loadSeq = 0;")
        end = "        return;\n      }\n"
        assert "\n    loadAndRender();\n  }" in page or "\n    await loadAndRender();\n  }" in page
        page = (page[:page.index("    let similarItems")] + page[at:page.index(end, page.index("drawUnread(")) + len(end)]
                + "      screen.innerHTML = '';\n      read.push(screen);\n    };\n    return loadAndRender();\n  }")
    else:
        end = "      return;\n    }\n"
        page = page[:page.index(end, page.index("drawUnread(")) + len(end)] + "    read.push(screen);\n  }"
    return page


@pytest.mark.parametrize("name", DETAIL_PAGES)
def test_a_detail_page_the_node_did_not_answer_for_is_drawn_at_the_nodes_first_sign(name):
    """ "reconnecting…" ends by itself: the page the person still looks at asks
    again at each first sign of the node until it is read — one he left does
    not, nor one the node answered for, with no such entity."""
    url, not_found = DETAIL_PAGES[name]
    out = _page(r"""async () => {
      const waiting = [];
      window.addEventListener = (type, fn, opts) => { if (type === 'sautium:reached' && opts.once) waiting.push(fn); };
      const sign = async node => { answers = node; sent.length = 0; waiting.splice(0).forEach(fn => fn()); await settle();
                                   return [sent.map(s => s[1]), shown(), waiting.length]; };
      const root = el('<div></div>').childNodes[0];
      const shown = () => { const p = root.querySelector('.placeholder-body'); return p && p.textContent; };
      const open = async node => { answers = node; sent.length = 0; await PAGE(root, 'a1'); await settle();
                                   return [sent.map(s => s[1]), shown(), !!root.querySelector('.back-link'), waiting.length]; };
      const out = { silent: await open([]), stillSilent: await sign([]), back: await sign([200]), read: read.length };
      out.stands = root.contains(read[0]);
      out.missing = await open([404]);
      await open([]); root.replaceChildren(); out.left = await sign([200]);
      return out;
    }""".replace("PAGE", name), _function("drawUnread"), _reading(name),
        "const read = [], followReach = () => {}, followPlaces = () => {}; window.goBack = () => {};")
    silent = "The node is not answering right now — reconnecting…"
    assert out["silent"] == [[url], silent, True, 1]
    assert out["stillSilent"] == [[url], silent, 1]
    assert (out["back"], out["read"], out["stands"]) == ([[url], None, 0], 1, True)
    assert out["missing"] == [[url], not_found, True, 0]
    assert out["left"] == [[], None, 0]


GEAR_NOTES = "\n".join([
    re.search(r"\n  const GEAR_NOTES_MAX = .*;", SHELL).group(0), _function("fmtNum"),
    "function open(root, g) {",
    _between("      const notesKey = `gear.notes:", "      const body = gearFrame("),
    "root.innerHTML = `" + _between('          <div class="notes-card">', '          <div class="gear-detail-actions">') + "`;",
    _between("      const notes = root.querySelector('#gearNotes');", "      const removeBtn = root.querySelector('[data-remove]');"),
    "}"])


def test_gear_notes_the_node_did_not_take_stay_and_are_sent_when_the_page_is_opened_again():
    """They save themselves a moment after the last key: a node away or a
    refusal is said, the words stand in the field, and the page opened anew
    shows them and sends them once more. Past the limit nothing is sent."""
    out = _page(r"""async () => {
      let due = null;
      globalThis.setTimeout = fn => { due = fn; return 1; };
      globalThis.clearTimeout = () => { due = null; };
      const g = { id: 7, notes: 'the node has these' };
      const root = el('<div></div>').childNodes[0];
      const field = () => root.querySelector('#gearNotes'), line = () => root.querySelector('#gearNotesLimit');
      const type = async (text, node, typedOn) => {
        answers = node; sent.length = 0;
        field().value = text; field().dispatchEvent(new Ev('input'));
        if (due) { const save = due; due = null; save(); }
        if (typedOn) { field().value = typedOn; typedHere.hold('gear.notes:7', typedOn); }
        const words = await said();
        return [sent.map(s => [s[0], s[1], s[2].notes]), words, field().value, typedHere.get('gear.notes:7') ?? null, g.notes];
      };
      const again = async node => { answers = node; sent.length = 0; open(root, g);
        const words = await said(); return [field().value, sent.map(s => s[2].notes), words, typedHere.get('gear.notes:7') ?? null]; };
      open(root, g);
      const out = { opened: [field().value, sent.length] };
      out.taken = await type(' new ones ', [200]);
      out.silent = await type('typed while it was away', []);
      out.againSilent = await again([]);
      out.refused = await type('typed for a refusal', [409]);
      out.again = await again([200]);
      out.onceMore = await again([]);
      out.typedOn = await type('first', [200], 'first and more');
      out.long = await type('x'.repeat(GEAR_NOTES_MAX + 1), []);
      out.longLine = [line().hidden, line().classList.contains('is-over'), line().textContent.replace(/\u00A0/g, ' ')];
      out.longAgain = (await again([])).slice(1, 3);
      return out;
    }""", GEAR_NOTES)
    assert out["opened"] == ["the node has these", 0]
    assert out["taken"] == [[["PUT", "/api/profile/gear/7", "new ones"]], [], " new ones ", None, " new ones "]
    away = "typed while it was away"
    assert out["silent"] == [[["PUT", "/api/profile/gear/7", away]], [SAID], away, away, " new ones "]
    assert out["againSilent"] == [away, [away], [SAID], away]
    assert out["refused"][1:4] == [[["gear.notes", "Notes not saved", "Refused here."]],
                                   "typed for a refusal", "typed for a refusal"]
    assert out["again"] == ["typed for a refusal", ["typed for a refusal"], [], None]
    assert out["onceMore"] == ["typed for a refusal", [], [], None]          # the node has them: nothing is sent
    assert out["typedOn"][2:4] == ["first and more", "first and more"]        # typed on while they were on their way
    assert out["long"][:2] == [[], []]
    assert out["longLine"] == [False, True, "4 001 of 4 000 characters — not saved until it is shorter"]
    assert out["longAgain"] == [[], []]


def test_edit_profile_closes_on_the_nodes_yes_alone():
    out = _page(r"""async () => {
      let drawn = 0;
      const render = () => { drawn += 1; }, addGearDrag = () => {};
      const PROFILE_ICONS = { close: '' }, COUNTRY_OPTIONS = [{ code: 'SE', name: 'Sweden' }, { code: 'UA', name: 'Ukraine' }];
      const sheet = () => document.querySelector('.add-gear-overlay'), q = s => sheet().querySelector(s);
      EDITOR
      const save = async node => {
        answers = node; sent.length = 0; q('[data-save]').click();
        const words = await said();
        return [sent.map(s => s[2]), !!sheet(), sheet() && [q('#editMsg').hidden, q('#editMsg').textContent, q('#editBio').value,
                                                            q('[data-save]').disabled], words, drawn];
      };
      openInlineProfileEditor({ display_name: 'Mira', city: 'Lund', country: 'SE', bio: 'Records on Sundays' });
      q('#editBio').value = '  Records every day ';
      const out = { silent: await save([]), refused: await save([422]) };
      q('#editBio').value = 'x'.repeat(BIO_MAX + 1); q('#editBio').dispatchEvent(new Ev('input')); out.long = await save([200]);
      q('#editBio').value = 'Records every day'; q('#editBio').dispatchEvent(new Ev('input')); out.taken = await save([200]);
      return out;
    }""".replace("EDITOR", _function("openInlineProfileEditor")),
        re.search(r"\n  const BIO_MAX = .*;", SHELL).group(0), _function("fmtNum"))
    typed = {"display_name": "Mira", "city": "Lund", "country": "SE", "bio": "Records every day"}
    assert out["silent"] == [[typed], True, [True, "", "  Records every day ", False], [SAID], 0]
    assert out["refused"] == [[typed], True, [False, "Not saved. Refused here.", "  Records every day ", False], [], 0]
    assert out["long"][0] == [] and out["long"][1] and out["long"][2][3] is True
    assert out["taken"] == [[typed], False, None, [], 1]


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
