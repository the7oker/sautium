"""The AI assistant screen under Node (WEB-FIXES-1): backend/static/auth.js and
app-shell.js's own `libraryWake` and `_hearAiWords`, run as written against a
node that says what the backend says.

- B-218: the screen's words — a CLI agent's install, sign-in or verdict, the
  AI canonization's batches — ride the Library stream by name. They were
  three streams of the screen's own beside the two every page holds: two tabs
  on the screen held eight connections, and a browser keeps six to a host
  over HTTP/1.1, so every other request of both tabs waited in the browser,
  signed as it was made, until a stream ended (the master's log of
  2026-11-30: 542 s). The page's persistent streams are the four below and no
  more.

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

STATIC = REPO_ROOT / "backend" / "static"
SHELL = (STATIC / "app-shell.js").read_text(encoding="utf-8")


def _object(name: str) -> str:
    start = SHELL.index(f"\n  const {name} = {{\n") + 1
    return SHELL[start:SHELL.index("\n  };\n", start) + len("\n  };")]


def _function(head: str) -> str:
    start = SHELL.index(f"\n  function {head} {{\n") + 1
    return SHELL[start:SHELL.index("\n  }\n", start) + len("\n  }")]


def test_the_pages_streams_are_the_four_it_needs_and_no_screen_opens_its_own():
    """Every sseStream the page opens, by its path: the multiplexed events
    (one per tab), the Library stream (every screen's wake), the browser
    output's channel while this tab is the output, and the Last.fm sign-in's
    while its sheet waits. A screen's word rides the Library stream by name."""
    opened = set()
    for name in ("app-shell.js", "player.js", "auth.js"):
        source = (STATIC / name).read_text(encoding="utf-8")
        for call in re.finditer(r"sseStream\(\s*(['\"])(.*?)\1", source, re.S):
            opened.add(call.group(2))
    assert opened == {"/api/events?tab=", "/api/player/browser/channel?tab=",
                      "/api/settings/library/stream", "/lastfm/auth/stream"}


_WORDS_DRIVER = r"""
'use strict';
const fs = require('node:fs'), vm = require('node:vm');
const [shaPath, authPath] = process.argv.slice(-2);
const ORIGIN = 'http://node.test:8800';
const sleep = ms => new Promise(r => setTimeout(r, ms));
const log = [];

// -- the node: the Library stream as routers/settings.py says it -----------
const live = new Set();
const enc = new TextEncoder();
let connections = 0;
function stream(signal) {
  let conn;
  const body = new ReadableStream({ start(c) { conn = c; } });
  live.add(conn);
  conn.enqueue(enc.encode('data: {}\n\n'));
  say('stream', { id: (++connections).toString(16).padStart(16, '0') }, conn);
  signal && signal.addEventListener('abort', () => live.delete(conn));
  return body;
}
function say(event, payload, only) {
  const text = (event ? `event: ${event}\n` : '') + `data: ${JSON.stringify(payload)}\n\n`;
  for (const conn of only ? [only] : live) conn.enqueue(enc.encode(text));
}
function drop() { for (const conn of live) conn.close(); live.clear(); }
function network(input, init = {}) {
  const url = new URL(String(input), ORIGIN);
  log.push(`${(init.method || 'GET').toUpperCase()} ${url.pathname}`);
  if (url.pathname === '/api/settings/library/stream') {
    return Promise.resolve(new Response(stream(init.signal), { status: 200, headers: { 'Content-Type': 'text/event-stream' } }));
  }
  return Promise.resolve(new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } }));
}

// -- the page ----------------------------------------------------------------
const store = new Map([['sautium.device_token', 'page token']]);
const winEvents = new EventTarget(), docEvents = new EventTarget();
const document = {
  readyState: 'complete', getElementById: () => null, hidden: false, visibilityState: 'visible',
  querySelectorAll: () => [],
  addEventListener: (...a) => docEvents.addEventListener(...a),
  removeEventListener: (...a) => docEvents.removeEventListener(...a),
  dispatchEvent: (e) => docEvents.dispatchEvent(e),
};
const g = {
  fetch: network, document,
  addEventListener: (...a) => winEvents.addEventListener(...a),
  removeEventListener: (...a) => winEvents.removeEventListener(...a),
  dispatchEvent: (e) => winEvents.dispatchEvent(e),
  localStorage: { getItem: k => store.get(k) ?? null, setItem: (k, v) => store.set(k, v), removeItem: k => store.delete(k) },
  sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  location: { origin: ORIGIN, hash: '#more/ai', pathname: '/', search: '', reload() {} },
  history: { replaceState() {} },
  crypto: globalThis.crypto, Headers, URL, Request: class extends Request {
    constructor(input, init) { super(new URL(String(input), ORIGIN), init); } },
  Response, TextEncoder, TextDecoder, CustomEvent, Event, DOMException, AbortController,
  setTimeout, clearTimeout, Promise, JSON, Set, Map,
  console: { log() {}, debug() {}, warn() {}, error() {} },
};
g.window = g;
g.Sautium = {};
vm.createContext(g);
for (const p of [shaPath, authPath]) vm.runInContext(fs.readFileSync(p, 'utf8'), g);
// The screen as app-shell.js has it; its reading counted
g.reads = 0;
vm.runInContext(`
  const parseHash = () => (location.hash || '').replace(/^#/, '') || 'home';
  const screenRoot = () => 'the window body';
  const renderAI = (root, opts) => { reads += 1; };
` + %(objects)s + '\nthis.libraryWake = libraryWake; this._hearAiWords = _hearAiWords;', g);

(async () => {
  const out = {};
  g.libraryWake.on(() => {});          // the page's stream, open before the screen is
  await sleep(80);
  g._hearAiWords();
  g._hearAiWords();                    // the screen drawn again: still one subscription
  for (const word of ['claude', 'codex', 'canonization']) { say(word, {}); await sleep(40); }
  out.words = g.reads;
  say('', {});                         // a wake of the library (a scan): not this screen's
  say('load', { load: {} });           // another screen's word
  await sleep(300);
  out.otherWords = g.reads;
  drop();                              // the connection ends: the next one may have missed a word
  await sleep(1400);
  out.reconnected = g.reads;
  g.location.hash = '#more/library';   // the screen leaves
  g.dispatchEvent(new Event('sautium:route'));
  say('claude', {}); say('canonization', {}); drop();
  await sleep(1400);
  out.left = g.reads;
  out.streams = log.filter(l => l.includes('stream'));
  process.stdout.write(JSON.stringify(out));
  process.exit(0);
})();
"""


def test_the_screens_words_ride_the_library_stream_and_leave_with_the_screen():
    objects = json.dumps(_object("libraryWake") + "\nlet _aiWords = null;\n" + _function("_hearAiWords()"))
    proc = subprocess.run([NODE, "-e", _WORDS_DRIVER % {"objects": objects}, "--",
                           str(STATIC / "sha256.js"), str(STATIC / "auth.js")],
                          capture_output=True, timeout=30)
    assert proc.returncode == 0, proc.stderr.decode()
    out = json.loads(proc.stdout)
    assert out["words"] == 3
    assert out["otherWords"] == 3
    assert out["reconnected"] == 4
    assert out["left"] == 4
    assert out["streams"] == ["GET /api/settings/library/stream"] * 3

