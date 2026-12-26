"""The AI assistant screen under Node (WEB-FIXES-1): backend/static/auth.js and
app-shell.js's own `libraryWake`, `_hearAiWords`, `renderAI`, `_renderAi` and
`_renderCodexBlock`, run as written against a node that says what the backend
says.

- B-218: the screen's words — a CLI agent's install, sign-in or verdict, the
  AI canonization's batches — ride among the Library's words by name. They
  were three streams of the screen's own beside the two every page then held:
  two tabs on the screen held eight connections, and a browser keeps six to a
  host over HTTP/1.1, so every other request of both tabs waited in the
  browser, signed as it was made, until a stream ended (the master's log of
  2026-11-30: 542 s).
- B-224: the Library's words ride the page's one stream, /api/events: a tab
  holds one connection to the node (three tabs held six while the Library had
  a stream of its own). The page's streams are the three below and no more.
- B-220: the provider picker offers what this install carries (the node's
  `providers`), a pick the node refused is said, and a pick the install does
  not carry — restored from another node's settings — says why.
- B-227: the OpenAI-compatible endpoint this install's environment configures
  is offered under its own name, shows its model and its key as the
  install's; a pick of one this install does not configure offers no key.
- B-607 (TERMS-2): what goes to a provider unasked — a mix's name, a device's
  look-up — is said in its card, for every provider alike, once it is set up.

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


def _function(head: str, prefix: str = "") -> str:
    start = SHELL.index(f"\n  {prefix}function {head} {{\n") + 1
    return SHELL[start:SHELL.index("\n  }\n", start) + len("\n  }")]


def test_a_tab_holds_one_stream_and_no_screen_opens_its_own():
    """Every sseStream the page opens, by its path: the multiplexed events
    (one per tab, the Library's words among them), the browser output's
    channel while this tab is the output, and the Last.fm sign-in's while its
    sheet waits. A screen's word rides among the Library's by name."""
    opened = set()
    for name in ("app-shell.js", "player.js", "auth.js"):
        source = (STATIC / name).read_text(encoding="utf-8")
        calls = re.findall(r"window\.sseStream\(\s*(?:\(\) => )?(?:(['\"])(.*?)\1)?", source, re.S)
        opened |= {path for _, path in calls}       # one whose path is not in the call reads ""
    assert opened == {"/api/events?tab=", "/api/player/browser/channel?", "/lastfm/auth/stream"}


_WORDS_DRIVER = r"""
'use strict';
const fs = require('node:fs'), vm = require('node:vm');
const [shaPath, authPath, playerPath] = process.argv.slice(-3);
const ORIGIN = 'http://node.test:8800';
const sleep = ms => new Promise(r => setTimeout(r, ms));
const log = [];

// -- the node: /api/events with the Library's words, as routers/player.py says them
const live = new Set();
const enc = new TextEncoder();
let connections = 0;
function stream(signal) {
  let conn;
  const body = new ReadableStream({ start(c) { conn = c; } });
  live.add(conn);
  conn.enqueue(enc.encode('data: {"t": "hello"}\n\n'));
  say('', null, conn);
  say('stream', { id: (++connections).toString(16).padStart(16, '0') }, conn);
  signal && signal.addEventListener('abort', () => live.delete(conn));
  return body;
}
function say(event, payload, only) {
  const text = `data: ${JSON.stringify({ t: 'library', d: { event: event || 'wake', data: payload } })}\n\n`;
  for (const conn of only ? [only] : live) conn.enqueue(enc.encode(text));
}
function drop() { for (const conn of live) conn.close(); live.clear(); }
function network(input, init = {}) {
  const url = new URL(String(input), ORIGIN);
  log.push(`${(init.method || 'GET').toUpperCase()} ${url.pathname}`);
  if (url.pathname === '/api/events') {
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
` + %(objects)s + '\nthis.libraryWake = libraryWake; this._hearAiWords = _hearAiWords;'
  + "\nwindow.addEventListener('sautium:library', e => libraryWake._heard(e.detail));", g);
// The page's one stream: player.js opens it at load and hands the Library's words on
vm.runInContext(fs.readFileSync(playerPath, 'utf8'), g);

(async () => {
  const out = {};
  await sleep(80);                     // the page's stream, open before the screen is
  g._hearAiWords();
  g._hearAiWords();                    // the screen drawn again: still one subscription
  for (const word of ['claude', 'codex', 'canonization']) { say(word, {}); await sleep(40); }
  out.words = g.reads;
  say('', null);                       // a wake of the library (a scan): not this screen's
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
  // a render that finished after the person left: it subscribes to nothing
  g._hearAiWords();
  say('canonization', {}); drop();
  await sleep(1400);
  out.lateRender = g.reads;
  out.streams = log.filter(l => l.includes('stream') || l.includes('/api/events'));
  process.stdout.write(JSON.stringify(out), () => process.exit(0));
})();
"""


def test_the_screens_words_ride_the_pages_one_stream_and_leave_with_the_screen():
    objects = json.dumps(_object("libraryWake") + "\nlet _aiWords = null;\n" + _function("_hearAiWords()"))
    proc = subprocess.run([NODE, "-e", _WORDS_DRIVER % {"objects": objects}, "--",
                           str(STATIC / "sha256.js"), str(STATIC / "auth.js"), str(STATIC / "player.js")],
                          capture_output=True, timeout=30)
    assert proc.returncode == 0, proc.stderr.decode()
    out = json.loads(proc.stdout)
    assert out["words"] == 3
    assert out["otherWords"] == 3
    assert out["reconnected"] == 4
    assert out["left"] == 4
    assert out["lateRender"] == 4
    assert out["streams"] == ["GET /api/events"] * 4


_SCREEN_DRIVER = r"""
'use strict';
const toasts = [], picked = [], put = [];
let answer = { status: 200, headers: {}, body: '{}' };
const fetch = async (path, init = {}) => {
  if ((init.method || 'GET') === 'PUT') {
    put.push([path, JSON.parse(init.body)]);
    return new Response(answer.body, { status: answer.status, headers: answer.headers });
  }
  if (path === '/api/settings/ai') return new Response(JSON.stringify(state), { status: 200 });
  return new Response('null', { status: 200 });
};
let state;
const notices = { get: () => null, toast: (t) => toasts.push(t) };
const escapeProfileHtml = s => String(s ?? '');
const SETTINGS_ICONS = { chev: '' };
const nodeHardware = async () => ({});
const dumpsOffered = () => false;
const nodeDatabases = async () => null;
const _renderAiCanon = () => '';
// the frame is the root itself here: what the screen paints into its body is the root's markup
const sectionFrame = (root) => root, paintBody = (body, html) => { body.innerHTML = html; };
const _fetchClaudeState = async () => ({ state: claudeState, signin: null });
let codexState = 'host_unsupported', claudeState = 'ready';
const _fetchCodexState = async () => ({ state: codexState, signin: null });
const _signinOutcome = () => {}, _claudeAccount = () => '', _codexVia = () => '', _signedInSince = () => '';
const _signinEndedBySignOut = () => '', _signinEndLine = () => '';
const _renderClaudeCodeBlock = () => '<claude-block>', _signinFailureLine = () => '';
const _renderCodexSigninPanel = () => '', _cliSigninProse = '';
let consoleStep = true;
const consoleCommandHtml = (args) => consoleStep ? `<code>./sautium ${args}</code>` : null;
const refreshAiAvailability = () => {}, render = () => {}, _hearAiWords = () => {};
const guide = { paint() {} };
const pickedOptions = [];
const openSettingsPicker = async ({ options }) => {
  picked.push(options.map(o => o.id)); pickedOptions.push(options); return choose; };
let choose = null;
// a root whose buttons are the data-actions its markup names
function screen() {
  const handlers = {};
  return {
    handlers,
    set innerHTML(html) { this.html = html; },
    get innerHTML() { return this.html; },
    querySelector: () => null,
    querySelectorAll(sel) {
      const action = (sel.match(/data-action="([^"]+)"/) || [])[1];
      if (!action || !this.html.includes(`data-action="${action}"`)) return [];
      return [{ addEventListener: (_, fn) => { handlers[action] = fn; } }];
    },
  };
}
%(code)s
(async () => {
  const out = {};
  const carried = ['claude_code', 'anthropic', 'openai'];
  // the Pi's image: Claude Code is the pick and Codex is not offered
  state = { provider: 'claude_code', providers: carried, model: 'sonnet', auth_state: 'oauth_signed_in',
            canonization: {} };
  let root = screen();
  await renderAI(root, { look: false });
  choose = 'anthropic';
  answer = { status: 409, headers: {}, body: JSON.stringify({ detail: 'This install does not carry that assistant.' }) };
  await root.handlers['pick-provider']({});
  out.offered = picked[0];
  out.put = put[0];
  out.refused = toasts.map(t => [t.kind, t.title, t.text]);
  // the node refused the pick as too old: said in the screen's words
  toasts.length = 0;
  answer = { status: 401, headers: { 'X-Sautium-Auth-Error': 'stale-ts' }, body: '{"detail":"stale timestamp"}' };
  await root.handlers['pick-provider']({});
  out.stale = toasts.map(t => [t.kind, t.title]);
  toasts.length = 0;
  answer = { status: 200, headers: {}, body: '{}' };
  await root.handlers['pick-provider']({});
  out.taken = toasts.length;
  // a pick restored from a node whose image carried Codex
  state = { provider: 'codex', providers: carried, model: null, auth_state: 'not_authenticated', canonization: {} };
  root = screen();
  await renderAI(root, { look: false });
  out.restored = root.html;
  // on a node with no console step (one set up by hand, B-318): the rebuild alone
  consoleStep = false;
  root = screen();
  await renderAI(root, { look: false });
  out.restoredByHand = root.html;
  consoleStep = true;
  state = { provider: 'claude_code', providers: carried, model: 'sonnet', auth_state: 'oauth_signed_in', canonization: {} };
  root = screen();
  await renderAI(root, { look: false });
  out.carried = root.html;
  // the endpoint the environment configures: offered by its name, picked again from the screen
  const compat = { name: 'Lab LLM', model: 'local-model' };
  state = { provider: 'anthropic', providers: [...carried, 'openai_compat'], compat, model: null,
            auth_state: 'api_key_set', canonization: {} };
  root = screen();
  await renderAI(root, { look: false });
  choose = null;
  await root.handlers['pick-provider']({});
  out.compatOffered = pickedOptions[pickedOptions.length - 1];
  state = { provider: 'openai_compat', providers: [...carried, 'openai_compat'], compat, model: null,
            auth_state: 'environment', canonization: {} };
  root = screen();
  await renderAI(root, { look: false });
  out.compatPicked = root.html;
  // its pick restored on a node whose environment configures none
  state = { provider: 'openai_compat', providers: carried, compat: null, model: null,
            auth_state: 'not_authenticated', canonization: {} };
  root = screen();
  await renderAI(root, { look: false });
  out.compatOutside = root.html;
  // each provider set up, and each still waiting for its sign-in or key; and none picked
  const every = [...carried, 'codex', 'openai_compat'];
  const draw = async (provider, auth_state) => {
    state = { provider, providers: every, compat, model: null, auth_state, canonization: {} };
    root = screen();
    await renderAI(root, { look: false });
    return root.html;
  };
  codexState = claudeState = 'ready';
  out.setUp = { claude_code: await draw('claude_code', 'oauth_signed_in'), codex: await draw('codex', 'oauth_signed_in'),
                anthropic: await draw('anthropic', 'api_key_set'), openai: await draw('openai', 'api_key_set'),
                openai_compat: await draw('openai_compat', 'environment') };
  codexState = claudeState = 'not_authed';
  out.notSetUp = { claude_code: await draw('claude_code', 'not_authenticated'), codex: await draw('codex', 'not_authenticated'),
                   anthropic: await draw('anthropic', 'not_authenticated'), openai: await draw('openai', 'not_authenticated'),
                   none: await draw(null, 'not_authenticated') };
  process.stdout.write(JSON.stringify(out));
})();
"""


def _screen() -> dict:
    code = "\n".join([
        "const " + SHELL[SHELL.index("PROVIDER_OPTIONS = ["):SHELL.index("];", SHELL.index("PROVIDER_OPTIONS = ["))] + "];",
        SHELL[SHELL.index("const providerLabel = "):SHELL.index(";\n", SHELL.index("const providerLabel = ")) + 1],
        "const " + SHELL[SHELL.index("MODEL_OPTIONS = {"):SHELL.index("\n  };", SHELL.index("MODEL_OPTIONS = {"))] + "\n};",
        _function("_errorMessage(resp)", "async "),
        _function("cameTooLate(resp)"),
        _function("_renderAi(ai, claudeState, codexState)"),
        _function("settingsGroup({ label = '', rows = '', card = '', line = '', buttons = '', extra = '', attrs = '', cardAttrs = '' } = {})"),
        _function("_renderCodexBlock(cx)"),
        _function("renderAI(root, { look = true } = {})", "async "),
    ])
    proc = subprocess.run([NODE, "-e", _SCREEN_DRIVER % {"code": code}], capture_output=True, timeout=30)
    assert proc.returncode == 0, proc.stderr.decode()
    return json.loads(proc.stdout)


def test_the_provider_picker_offers_what_this_install_carries():
    assert _screen()["offered"] == ["claude_code", "anthropic", "openai"]


def test_a_pick_the_node_refused_is_said_and_one_it_took_is_not():
    out = _screen()
    assert out["put"] == ["/api/settings/ai/provider", {"provider": "anthropic"}]
    assert out["refused"] == [["error", "Provider not changed", "This install does not carry that assistant."]]
    assert out["stale"] == [["info", "Provider not changed"]]
    assert out["taken"] == 0


def test_a_pick_this_install_does_not_carry_stays_and_says_why():
    out = _screen()
    assert "OpenAI Codex (subscription)" in out["restored"]
    assert "Not in this install" in out["restored"]
    assert "set up without Codex" in out["restored"]
    assert "or run this on the machine: <code>./sautium setup --assistant codex</code>" in out["restored"]
    by_hand = " ".join(out["restoredByHand"].split())
    assert ("set up without Codex. Rebuild the Sautium image, which bakes the CLI in, or use the "
            "<b>Sautium Desktop Launcher</b>.") in by_hand and "run this on the machine" not in by_hand
    assert "Not in this install" not in out["carried"]


def test_an_image_without_claude_code_says_the_console_step_only_where_the_node_has_one():
    """The Setup row of an image without Claude Code: the rebuild, the
    launcher, and the console's step where the node has one — a node set up
    by hand has none (B-318)."""
    driver = "\n".join([
        "'use strict';",
        "let consoleStep = true;",
        "const consoleCommandHtml = (args) => consoleStep ? `<code>./sautium ${args}</code>` : null;",
        "const _cliSigninProse = '';",
        _function("_renderClaudeCodeBlock(cc)"),
        "const say = () => _renderClaudeCodeBlock({ state: 'host_unsupported' }).split(/\\s+/).join(' ');",
        "const out = { step: say() };",
        "consoleStep = false;",
        "out.byHand = say();",
        "process.stdout.write(JSON.stringify(out));",
    ])
    proc = subprocess.run([NODE, "-e", driver], capture_output=True, timeout=30)
    assert proc.returncode == 0, proc.stderr.decode()
    out = json.loads(proc.stdout)
    head = ("This install was set up without Claude Code. Rebuild the Sautium image, which bakes the CLI in, or "
            "use the <b>Sautium Desktop Launcher</b>")
    assert f"{head}, or run this on the machine: <code>./sautium setup --assistant claude</code>" in out["step"]
    assert f"{head}." in out["byHand"] and "run this on the machine" not in out["byHand"]


def test_the_endpoint_the_environment_configures_is_offered_by_its_name_and_shows_what_is_the_installs():
    out = _screen()
    assert {"id": "openai_compat", "label": "Lab LLM"} in out["compatOffered"]
    assert "Lab LLM" in out["compatPicked"] and "local-model" in out["compatPicked"]
    assert "Set up with this install" in out["compatPicked"]
    assert 'data-action="sign-in"' not in out["compatPicked"]
    assert 'data-action="pick-model"' not in out["compatPicked"]


def test_an_endpoint_this_install_does_not_configure_offers_no_key():
    out = _screen()
    assert "Custom API" in out["compatOutside"] and "Not in this install" in out["compatOutside"]
    assert "Sign in / set key" not in out["compatOutside"]


UNASKED = ("Naming your mixes uses this provider too. Looking up your gear uses Claude Code or an Anthropic key, "
           "whichever provider you chose. Neither asks each time.")


def test_what_goes_to_a_provider_unasked_is_said_once_one_is_set_up():
    out = _screen()
    assert {p: html.count(UNASKED) for p, html in out["setUp"].items()} == dict.fromkeys(
        ("claude_code", "codex", "anthropic", "openai", "openai_compat"), 1)
    assert not [p for p, html in out["notSetUp"].items() if "Naming your mixes" in html]
    # nor for a pick this install does not carry
    assert "Naming your mixes" not in out["restored"] + out["compatOutside"]


def test_a_pasted_code_keeps_its_row_disabled_while_the_cli_checks_it():
    """The CLI takes one code per prompt (AUTH-LOWS-2): from a pasted code
    until it asks again the row stays where it was, disabled, saying the code
    is being checked — it does not leave and come back (the owner's word,
    2026-12-14); asked again, it is open and says so."""
    driver = "\n".join([
        "'use strict';",
        "const _cliSigninProse = '';",
        "const escapeProfileHtml = (s) => String(s);",
        "const SITE_URL = 'https://site.invalid', escapeHtml = escapeProfileHtml;",
        _function("outLink(url)"),
        _function("outAnchor(url, inner, cls = '')"),
        _function("_signinLink(url, label)"),
        _function("_renderClaudeSigninPanel(cc)"),
        "const panel = (signin) => _renderClaudeSigninPanel({ launcher_mode: false, signin: { running: true,"
        " url: 'https://example.invalid/oauth', ...signin } });",
        "process.stdout.write(JSON.stringify({",
        "  before: panel({ accepts_code: false, code_sent: false }),",
        "  prompt: panel({ accepts_code: true, code_sent: false }),",
        "  checking: panel({ accepts_code: false, code_sent: true }),",
        "  again: panel({ accepts_code: true, code_sent: true }),",
        "}));",
    ])
    proc = subprocess.run([NODE, "-e", driver], capture_output=True, timeout=30)
    assert proc.returncode == 0, proc.stderr.decode()
    out = json.loads(proc.stdout)
    assert 'id="ccSigninCode"' not in out["before"]

    def row(html):
        field = re.search(r'<input[^>]*id="ccSigninCode"[^>]*>', html).group(0)
        button = re.search(r'<button[^>]*data-action="cc-signin-code"[^>]*>', html).group(0)
        line = re.search(r'<div class="helper-line" data-cc-code-msg([^>]*)>([^<]*)</div>', html)
        return "disabled" in field, "disabled" in button, "hidden" in line.group(1), line.group(2)

    assert row(out["prompt"]) == (False, False, True, "")
    assert row(out["checking"]) == (True, True, False, "Checking the code…")
    field_off, button_off, hidden, said = row(out["again"])
    assert (field_off, button_off, hidden) == (False, False, False)
    assert said.startswith("The sign-in asks for a code again")


SIGNED_OUT_WORDS = "Sign out › All other devices ended this sign-in. Start it again."


def test_a_sign_in_a_sign_out_ended_says_so_where_its_failure_would():
    """B-443: Sign out › "All other devices" ends an agent's sign-in under way
    (routers/settings._signins_follow_grant), and the run's end says so on
    the AI screen — under Sign in, and under a block still signed in (a
    switch of accounts) — not as a failure; a failure, and the page's own
    Cancel, read as before."""
    driver = "\n".join([
        "'use strict';",
        "const _cliSigninProse = '';",
        "const escapeProfileHtml = (text) => String(text);",
        "const _codexVia = () => 'Signed in with ChatGPT', _signedInSince = () => '', _claudeAccount = () => '';",
        "const consoleCommandHtml = () => null;",
        SHELL[SHELL.index("const SIGNIN_ENDED_BY_SIGN_OUT"):SHELL.index(";\n", SHELL.index("const SIGNIN_ENDED_BY_SIGN_OUT")) + 1],
        _function("_signinEndedBySignOut(sg)"),
        _function("_signinLandedLine(sg)"),
        _function("_signinFailureLine(sg)"),
        _function("_signinEndLine(sg, refused, agentName)"),
        _function("_renderCodexBlock(cx)"),
        _function("_renderClaudeCodeBlock(cc)"),
        "const ended = { running: false, cancelled: true, cancelled_by: 'sign_out', error: null, completed: false };",
        "const out = {",
        "  codexOut: _renderCodexBlock({ state: 'not_authed', signin: ended }),",
        "  claudeOut: _renderClaudeCodeBlock({ state: 'not_authed', signin: ended }),",
        "  codexSwitch: _renderCodexBlock({ state: 'ready', signin: ended, auth_method: 'chatgpt' }),",
        "  claudeSwitch: _renderClaudeCodeBlock({ state: 'ready', signin: ended }),",
        "  failed: _renderCodexBlock({ state: 'not_authed', signin: { running: false, error: 'Sign-in timed out' } }),",
        "  cancelled: _renderClaudeCodeBlock({ state: 'not_authed',",
        "                                      signin: { running: false, cancelled: true, cancelled_by: null, error: null } }),",
        "};",
        "process.stdout.write(JSON.stringify(out));",
    ])
    proc = subprocess.run([NODE, "-e", driver], capture_output=True, timeout=30)
    assert proc.returncode == 0, proc.stderr.decode()
    out = json.loads(proc.stdout)
    line = f'<div class="row-stack-sub">{SIGNED_OUT_WORDS}</div>'
    for block in ("codexOut", "claudeOut", "codexSwitch", "claudeSwitch"):
        assert line in out[block], block
    assert ">Try again</button>" in out["codexOut"] and ">Try again</button>" in out["claudeOut"]
    assert "Sign-in timed out" in out["failed"] and "color-negative" in out["failed"]
    assert SIGNED_OUT_WORDS not in out["failed"] and SIGNED_OUT_WORDS not in out["cancelled"]
    assert ">Sign in to Claude</button>" in out["cancelled"]


LANDED_WORDS = "The sign-in had finished before it could be stopped, so it stands."


def _blocks(calls: str) -> dict:
    """The AI screen's two agent blocks, as written, rendering `calls`."""
    driver = "\n".join([
        "'use strict';",
        "const _cliSigninProse = '';",
        "const escapeProfileHtml = (text) => String(text);",
        "const _codexVia = () => 'Signed in with ChatGPT', _signedInSince = () => '', _claudeAccount = () => '';",
        "const consoleCommandHtml = () => null;",
        SHELL[SHELL.index("const SIGNIN_ENDED_BY_SIGN_OUT"):SHELL.index(";\n", SHELL.index("const SIGNIN_ENDED_BY_SIGN_OUT")) + 1],
        _function("_signinEndedBySignOut(sg)"),
        _function("_signinLandedLine(sg)"),
        _function("_signinFailureLine(sg)"),
        _function("_signinEndLine(sg, refused, agentName)"),
        _function("_cannotRunBlock(name, st, action)"),
        _function("_renderCodexBlock(cx)"),
        _function("_renderClaudeCodeBlock(cc)"),
        f"process.stdout.write(JSON.stringify({calls}));",
    ])
    proc = subprocess.run([NODE, "-e", driver], capture_output=True, timeout=30)
    assert proc.returncode == 0, proc.stderr.decode()
    return {k: " ".join(v.split()) for k, v in json.loads(proc.stdout).items()}


def test_a_sign_in_stopped_after_its_cli_stored_it_is_said_as_one():
    """B-455: a run the node stopped — Cancel, the deadline, a sign-out —
    whose CLI had stored its sign-in first ends `completed`: the block reads
    signed in and says the run had finished, never a failure or the
    sign-out's "start it again"."""
    out = _blocks("""{
      cancelled: _renderClaudeCodeBlock({ state: 'ready', signin: { running: false, cancelled: true,
                                          cancelled_by: null, completed: true, error: null } }),
      bySignOut: _renderCodexBlock({ state: 'ready', auth_method: 'chatgpt', signin: { running: false,
                                     cancelled: true, cancelled_by: 'sign_out', completed: true, error: null } }),
      timedOut: _renderClaudeCodeBlock({ state: 'ready', signin: { running: false, timed_out: true,
                                         completed: true, error: null } }),
      byItself: _renderClaudeCodeBlock({ state: 'ready', signin: { running: false, completed: true,
                                         cancelled: false, timed_out: false, error: null } }),
    }""")
    line = f'<div class="row-stack-sub">{LANDED_WORDS}</div>'
    for block in ("cancelled", "bySignOut", "timedOut"):
        assert line in out[block] and SIGNED_OUT_WORDS not in out[block], block
        assert "Signed in" in out[block] and "failed" not in out[block], block
    assert LANDED_WORDS not in out["byItself"]


def test_a_program_that_cannot_run_here_says_the_system_s_words_and_what_helps():
    """B-462: the found CLI's program would not start at the status look —
    on the Mac launcher, Claude Code's placeholder ("Exec format error").
    The block says so with the system's words; on the launcher it offers the
    install again (which runs the program before it keeps it), elsewhere the
    node's update; no sign-in is offered, which could not run either."""
    out = _blocks("""{
      launcher: _renderClaudeCodeBlock({ state: 'cannot_run', launcher_mode: true,
                                         cannot_run: { reason: 'Exec format error', since: 'x' },
                                         install: { running: false, error: null } }),
      installing: _renderClaudeCodeBlock({ state: 'cannot_run', launcher_mode: true,
                                           cannot_run: { reason: 'Exec format error', since: 'x' },
                                           install: { running: true, error: null } }),
      failed: _renderCodexBlock({ state: 'cannot_run', launcher_mode: true,
                                  cannot_run: { reason: 'Exec format error', since: 'x' },
                                  install: { running: false,
                                             error: 'The download brought no Codex program for this computer (darwin-arm64). Try again.' } }),
      image: _renderCodexBlock({ state: 'cannot_run', launcher_mode: false,
                                 cannot_run: { reason: 'Permission denied', since: 'x' } }),
    }""")
    assert ("Claude Code is installed, but its program does not run on this computer (the system said: "
            "Exec format error). Install it again: Sautium puts in this release's version for this computer "
            "and checks that it starts.") in out["launcher"]
    assert 'data-action="cc-install" >Install again</button>' in out["launcher"]
    assert 'data-action="cc-install" disabled>Installing…</button>' in out["installing"]
    assert 'data-action="cx-install"' in out["failed"]
    assert "The download brought no Codex program for this computer (darwin-arm64). Try again." in out["failed"]
    assert ("Codex is installed, but its program does not run on this computer (the system said: "
            "Permission denied). Update Sautium on this machine, or rebuild its image.") in out["image"]
    assert "data-action" not in out["image"]
    for block in out.values():
        assert "signin" not in block and "Signed in" not in block


# -- the "Not sure" list (AI-CANON-UNSURE-1, B-486) ---------------------------

_PICKS_DRIVER = r"""
'use strict';
const vm = require('node:vm');
const { code, cases, said } = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const escape = s => String(s).replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
const ctx = { escapeProfileHtml: escape };
vm.runInNewContext(code + `
  this.block = canonPicksHtml; this.applied = canonApplied; this.not = canonNotApplied;`, ctx);
process.stdout.write(JSON.stringify({
  blocks: cases.map(picks => ctx.block(picks).replace(/\s+/g, ' ')),
  said: said.map(([p, res]) => ctx.not(p, res) || ctx.applied(p, res)) }));
"""


def _picks_code() -> str:
    block = SHELL[SHELL.index("  let _aiCanonPicks = [];"):SHELL.index("  // AI canonization tier — toggle")]
    words = SHELL[SHELL.index("  const _CANON_TOAST"):SHELL.index("  async function undoCanonApply")]
    return block + words


def _picks(cases, said=()):
    import html
    proc = subprocess.run([NODE, "-e", _PICKS_DRIVER], capture_output=True,
                          input=json.dumps({"code": _picks_code(), "cases": cases, "said": list(said)}).encode())
    assert proc.returncode == 0, proc.stderr.decode()
    out = json.loads(proc.stdout)
    lines = [[ln.strip() for ln in html.unescape(re.sub(r"<[^>]+>", "|", b)).split("|") if ln.strip()]
             for b in out["blocks"]]
    return out["blocks"], out["said"], lines


def _pick(name, to, files, conf="med", **kw):
    return {"kind": "artist", "name": name, "artist_id": "a", "mbid": f"gid-{name}", "to": to, "about": "",
            "conf": conf, "why": "as stored", "files": files, "tracks": sum(f["tracks"] for f in files),
            "joint": None, "approved": False, "wait": "answers", **kw}


def _one(title, tracks=1, whole=False):
    return {"title": title, "tracks": tracks, "whole": whole}


FIVE = [_pick("E-Mantra & XOA", "E‐Mantra", [_one("Stapanii Timpului")], joint="first",
              about="Romanian goa trance, downtempo and ambient project"),
        _pick("Ohashi Trio", "大橋トリオ", [_one("ALL TIME SUPER GUEST")], about="Person · Japan · 1978–"),
        _pick("R. Goodwin", "Ron Goodwin", [_one("5")], about="English composer"),
        _pick("Soil & ''Pimp'' Sessions with Tomoyasu Hotei", "SOIL&“PIMP”SESSIONS", [_one("ALL TIME SUPER GUEST")],
              joint="first", about="Group · Japan · 2001–"),
        _pick("B.Darin", "Bobby Darin", [_one("5")], conf="low", about="Person · United States · 1936–1973")]


def test_the_not_sure_list_shows_the_masters_five_as_the_owner_approved_them():
    """§ 4.4 of the proposal: the heading and its line; per row the names
    (MusicBrainz's a link to its page), MusicBrainz's caption, the files, the
    joint-credit note on the two joint credits, the level and reason, Not
    this one and Apply; Apply all under the list. Every name is escaped."""
    raw, _said, (lines,) = _picks([FIVE])
    (block,) = raw
    assert block.startswith('<div class="form-group canon-picks">')
    assert lines[:2] == ["Not sure", "The AI named a match for each of these but was not sure, so nothing was "
                                     "changed. Apply the right ones; Not this one asks the AI again without that pick."]
    assert block.count('data-action="canon-pick-apply"') == 5 and block.count('data-action="canon-pick-refuse"') == 5
    assert all(f'data-pick="{i}"' in block for i in range(5))
    assert '<span class="from">E-Mantra &#38; XOA</span><span class="arrow">→</span>' in block
    assert ('<a class="to" href="https://musicbrainz.org/artist/gid-Ohashi%20Trio" target="_blank" '
            'rel="noopener">大橋トリオ</a>') in block
    assert "Soil &#38; &#39;&#39;Pimp&#39;&#39; Sessions with Tomoyasu Hotei" in block
    assert lines[lines.index("E-Mantra & XOA"):lines.index("Ohashi Trio")] == [
        "E-Mantra & XOA", "→", "E‐Mantra", "MusicBrainz: Romanian goa trance, downtempo and ambient project",
        "Your files: 1 track on “Stapanii Timpului”",
        "A joint credit: the pick names only its first artist. The track is listed under E‐Mantra alone; "
        "the other names stay in its tags.",
        "Fairly sure: as stored", "Not this one", "Apply"]
    assert lines[lines.index("Ohashi Trio"):lines.index("R. Goodwin")] == [
        "Ohashi Trio", "→", "大橋トリオ", "MusicBrainz: Person · Japan · 1978–",
        "Your files: 1 track on “ALL TIME SUPER GUEST”", "Fairly sure: as stored", "Not this one", "Apply"]
    assert ("A joint credit: the pick names only its first artist. The track is listed under SOIL&“PIMP”SESSIONS "
            "alone; the other names stay in its tags.") in lines
    assert lines[lines.index("B.Darin"):] == [
        "B.Darin", "→", "Bobby Darin", "MusicBrainz: Person · United States · 1936–1973",
        "Your files: 1 track on “5”", "Far from sure: as stored", "Not this one", "Apply", "Apply all 5"]
    assert sum(ln.startswith("A joint credit") for ln in lines) == 2


def test_a_rows_files_its_joint_note_and_a_waiting_pick_say_what_they_are():
    """The files: an album held whole by its title, in part by its tracks,
    up to three named and the rest counted; a joint credit of several
    tracks, or whose pick is not its first artist; a pick of the same
    spelling shows the one name; a pick he applied that waits says for what
    in Apply's place, and Apply all counts only the rows that can be applied
    — from two; an album's row says whose it is and what MusicBrainz says the
    group is; nothing to say is no block."""
    whole = [_one("Stygian", 9, True)]
    two = [_one("Stygian", 9, True), _one("Oblivion", 8, True)]
    mixed = [_one("Stygian", 9, True), _one("Clusters", 2)]
    seven = [_one(t, 9, True) for t in ("Stygian", "Oblivion", "Drifting", "A", "B", "C", "D")]
    cases = [[_pick("Kaji", "Kaji", whole, why="")],
             [_pick("X", "Y", two, approved=True), _pick("Z", "W", mixed)],
             [_pick("X & Q", "Y", seven, joint="other", conf="low", why="", approved=True, wait="catalogue"),
              {"kind": "album", "album_id": "al-1", "name": "Lantern <9>", "artist": "Steve Reich", "mbid": "rg-1",
               "to": "Quiet Harbour", "about": "Album · Live · 2009", "conf": "med", "why": "the folder",
               "approved": False, "wait": "answers"}],
             [_pick("P", "Q", [_one("Clusters", 3)]), _pick("R", "S", [_one("Clusters", 3)])],
             []]
    raw, _said, text = _picks(cases)
    assert '<span class="from">' not in raw[0] and '>Kaji</a>' in raw[0]
    assert "Your files: the album “Stygian”" in text[0] and "Fairly sure." in text[0]
    assert "Apply all" not in raw[0]
    assert "Your files: the albums “Stygian” and “Oblivion”" in text[1]
    assert "Your files: the album “Stygian” and 2 tracks on “Clusters”" in text[1]
    assert "Applies when MusicBrainz's answers arrive." in text[1] and raw[1].count("canon-pick-apply") == 1
    assert "Apply all" not in raw[1]
    assert "Your files: the albums “Stygian”, “Oblivion”, “Drifting” and 4 more" in text[2]
    assert ("A joint credit: the pick names only one of its artists, not the first. The 63 tracks are listed "
            "under Y alone; the other names stay in their tags.") in text[2]
    assert "Far from sure." in text[2] and "Applies when the MusicBrainz catalogue has loaded." in text[2]
    assert "Lantern &#60;9&#62;" in raw[2]
    assert 'href="https://musicbrainz.org/release-group/rg-1"' in raw[2]
    assert "Album by Steve Reich. MusicBrainz: Album · Live · 2009" in text[2]
    assert "Fairly sure: the folder" in text[2] and "Apply all" not in raw[2]
    assert "Your files: 3 tracks on “Clusters”" in text[3] and "Apply all 2" in text[3]
    assert raw[4] == ""


def test_each_answer_on_a_pick_is_said_in_the_owners_words():
    """The toasts' words (§ 4.2): Apply as it went — a new name, the same
    name, an album, kept waiting for answers or the catalogue — and each
    reason nothing was applied."""
    rename, same = FIVE[1], {**FIVE[4], "to": "B.Darin"}
    album = {"kind": "album", "album_id": "al-1", "name": "Stygian", "artist": "Steve Reich", "mbid": "rg-1",
             "to": "Stygian (Deluxe)", "about": "", "conf": "med", "why": "", "approved": False}
    said = [(rename, {"outcome": "applied"}), (same, {"outcome": "applied"}), (album, {"outcome": "applied"}),
            (rename, {"outcome": "waits", "wait": "answers"}), (rename, {"outcome": "waits", "wait": "catalogue"}),
            (rename, {"outcome": "changed"}), (rename, {"outcome": "settled"}), (rename, {"outcome": "gone"}),
            (rename, {"outcome": "linked"}), (album, {"outcome": "refuted"}),
            (rename, {"outcome": "error", "error": "HTTP 500"})]
    _raw, words, _text = _picks([], said)
    assert words == [
        "Ohashi Trio is now 大橋トリオ.",
        "B.Darin is now linked to its MusicBrainz artist.",
        "“Stygian” is now linked to MusicBrainz's “Stygian (Deluxe)”.",
        "Ohashi Trio becomes 大橋トリオ when MusicBrainz's answers arrive.",
        "Ohashi Trio becomes 大橋トリオ when the MusicBrainz catalogue has loaded.",
        "Nothing was applied: the AI's pick for Ohashi Trio changed meanwhile. The list shows the new one.",
        "Nothing was applied: Ohashi Trio was settled meanwhile without the AI.",
        "Nothing was applied: MusicBrainz no longer has 大橋トリオ. The next run asks the AI about Ohashi Trio again.",
        "Nothing was applied: the library now links Ohashi Trio to another MusicBrainz artist.",
        "Nothing was applied: “Stygian (Deluxe)” no longer holds enough of the album's tracks.",
        "Nothing was applied: HTTP 500"]


_TOASTS_DRIVER = r"""
'use strict';
const vm = require('node:vm');
const { code, answers } = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const toasts = [], posted = [];
const escape = s => String(s).replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
const ctx = { escapeProfileHtml: escape, notices: { toast: t => toasts.push(t) },
              fetch: async (url, init) => { posted.push([url, JSON.parse(init.body)]);
                                            return { ok: true, json: async () => answers.shift() }; } };
vm.runInNewContext(code + `
  this.apply = applyCanonPicks;
  this.refuse = refuseCanonPick;`, ctx);
const pick = { kind: 'artist', name: 'Ohashi Trio', mbid: 'g-1', to: '大橋トリオ' };
(async () => {
  await ctx.apply([pick]);                         // a run applied it first: no Undo
  await ctx.apply([pick]);                         // his: Undo, which the load refuses
  await toasts[1].action.run();
  await ctx.refuse(pick);                          // a row turned: Undo
  await ctx.refuse(pick);                          // a run's verdict withdrawn, no row: no Undo
  await ctx.refuse(pick);                          // the load holds the verdict
  process.stdout.write(JSON.stringify({
    toasts: toasts.map(t => ({ kind: t.kind, key: t.key, text: t.text, undo: t.action ? t.action.label : null })),
    posted }));
})();
"""


def test_an_apply_says_its_undo_only_where_there_is_his_to_undo_and_an_undo_says_its_failure():
    """A pick a run applied first is said applied with no Undo; an Undo the
    node refused for a row says the node's reason. Not this one offers its
    Undo only where it turned a row of the list, and a refusal the node did
    not take says why."""
    code = SHELL[SHELL.index("  const _CANON_TOAST"):SHELL.index("  // Both CLI agents sign in headless")]
    busy = "the MusicBrainz catalogue is loading; try again when it has loaded"
    answers = [{"results": [{"outcome": "applied", "undo": False}]}, {"results": [{"outcome": "applied"}]},
               {"results": [{"outcome": "error", "error": busy}]},
               {"asked": True, "undo": True}, {"asked": False, "undo": False}, {"error": busy}]
    proc = subprocess.run([NODE, "-e", _TOASTS_DRIVER], capture_output=True,
                          input=json.dumps({"code": code, "answers": answers}).encode())
    assert proc.returncode == 0, proc.stderr.decode()
    out = json.loads(proc.stdout)
    assert out["toasts"] == [
        {"kind": "success", "key": "ai.canon.pick", "text": "Ohashi Trio is now 大橋トリオ.", "undo": None},
        {"kind": "success", "key": "ai.canon.pick", "text": "Ohashi Trio is now 大橋トリオ.", "undo": "Undo"},
        {"kind": "error", "key": "ai.canon.pick", "text": f"The undo did not go through: {busy}", "undo": None},
        {"kind": "info", "key": "ai.canon.pick",
         "text": "Ohashi Trio stays as it is. The AI is asked again, told it is not 大橋トリオ.", "undo": "Undo"},
        {"kind": "info", "key": "ai.canon.pick",
         "text": "Ohashi Trio stays as it is. The next run asks the AI again, told it is not 大橋トリオ.",
         "undo": None},
        {"kind": "error", "key": "ai.canon.pick", "text": f"Nothing was changed: {busy}", "undo": None}]
    assert out["posted"][2] == ["/api/settings/ai/canonization/picks/undo",
                                {"of": "apply", "picks": [{"kind": "artist", "key": "Ohashi Trio", "mbid": "g-1"}]}]
