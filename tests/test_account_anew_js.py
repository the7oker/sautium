"""The page's way out of a password lost before the account had a key (B-702):
auth.js run whole on a page (tests/dom_page.js), against a node that answers
its status. The sign-in names it where the status does; the form says what
stays and what goes before the press, sends the word `anew` with the setup
code, and has a way back; a key laid meanwhile leaves the account, in the
node's words; a launcher's node is pointed at its window; Profile's row goes
with the key."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from desktop import setup_words

REPO = Path(__file__).resolve().parents[1]
STATIC = REPO / "backend" / "static"
SHELL = (STATIC / "app-shell.js").read_text(encoding="utf-8")
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")

DRIVER = r"""
'use strict';
const fs = require('node:fs'), vm = require('node:vm');
const { Window, Ev } = require(process.argv[1]);
const [, , shaPath, authPath] = process.argv;
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const settle = async () => { for (let i = 0; i < 20; i++) await new Promise(r => setImmediate(r)); };

function page({ status, token = 'page token', reply = true }) {
  const win = new Window(), document = win.document, store = new Map(token ? [['sautium.device_token', token]] : []);
  document.readyState = 'complete';
  document.getElementById = id => document.querySelector('#' + id);
  const make = document.createElement.bind(document);
  document.createElement = tag => Object.assign(make(tag), { showModal() { this.open = true; } });
  const g = { document, reloads: 0, made: [],
    // Its status alone: what else is asked (the phrase's box) is the way to the node cut
    fetch: async (path) => { if (path === '/api/auth/status') return new Response(JSON.stringify(status)); throw new TypeError('cut'); },
    addEventListener: (...a) => win.addEventListener(...a), dispatchEvent: e => win.dispatchEvent(e),
    localStorage: { getItem: k => store.get(k) ?? null, setItem: (k, v) => store.set(k, v), removeItem: k => store.delete(k) },
    sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    location: { origin: 'http://node.test:8800', hash: '', pathname: '/', search: '', reload() { g.reloads += 1; } },
    history: { replaceState() {} }, crypto: globalThis.crypto, Headers, URL, Response, Request, TextEncoder, TextDecoder,
    CustomEvent, Event, DOMException, AbortController, setTimeout, clearTimeout, setImmediate, console };
  g.window = g; g.Sautium = {};
  vm.createContext(g);
  for (const p of [shaPath, authPath]) vm.runInContext(fs.readFileSync(p, 'utf8'), g);
  g.Sautium.auth.createAccount = async (...given) => { g.made.push(given); return reply; };
  const gate = () => document.getElementById('auth-gate');
  const at = id => document.getElementById(id);
  const view = () => gate() && ({
    title: gate().querySelector('.confirm-title').textContent,
    msg: at('auth-gate-msg').textContent.replace(/ⓘ/g, '').replace(/\s+/g, ' ').trim(),
    fields: gate().querySelectorAll('input').filter(i => i.id).map(i => i.id),
    said: at('auth-gate-fields').textContent.replace(/\s+/g, ' ').trim(),
    lost: !!at('auth-gate-anew'), back: !at('auth-gate-back').hidden,
    submit: at('auth-gate-submit').hidden ? null : at('auth-gate-submit').textContent,
    single: at('auth-gate-form-actions').classList.contains('single') });
  const type = values => { for (const [id, v] of Object.entries(values)) at(id).value = v; };
  const press = async id => { at(id).dispatchEvent(new Ev('click', { bubbles: true, cancelable: true })); await settle(); };
  return { g, store, gate, view, type, press, open: async (o) => { g.Sautium.auth.showLoginGate(o); await settle(); } };
}

(async () => {
  const out = {}, base = input.status;
  // the sign-in: the way in, there and back, and the form sent
  let p = page({ status: base, token: null });
  await settle();
  out.signIn = p.view();
  await p.press('auth-gate-anew');
  out.form = p.view();
  await p.press('auth-gate-back');
  out.backAtSignIn = { reloads: p.g.reloads };
  p = page({ status: base, token: null });
  await settle();
  await p.press('auth-gate-anew');
  p.type({ 'auth-user': 'second', 'auth-pass': 'lanterns amber ford seven', 'auth-setup': 'AAAA-AAAA' });
  await p.press('auth-gate-submit');
  out.sent = { made: p.g.made, reloads: p.g.reloads };

  // over a signed-in page: Back leaves it as it was; its token dead meanwhile, the boot asks to sign in
  p = page({ status: base });
  await p.open({ anew: true });
  out.over = p.view();
  await p.press('auth-gate-back');
  out.left = { gate: !!p.gate(), reloads: p.g.reloads };
  await p.open({ anew: true });
  p.store.delete('sautium.device_token');
  await p.press('auth-gate-back');
  out.dead = { reloads: p.g.reloads };

  // the key laid before the form opened, and while it was open
  p = page({ status: { ...base, begin_anew: null, key: 'ready' } });
  await p.open({ anew: true });
  out.late = p.view();
  await p.press('auth-gate-submit');
  out.lateSent = p.g.made.length;
  p = page({ status: base, reply: "The account's key was finished meanwhile" });
  await p.open({ anew: true });
  p.type({ 'auth-user': 'second', 'auth-pass': 'lanterns amber ford seven', 'auth-setup': 'AAAA-AAAA' });
  await p.press('auth-gate-submit');
  out.meanwhile = p.view();

  // the account taken back meanwhile: the node has none, and is set up as at a first run
  p = page({ status: { ...base, begin_anew: null, begin_anew_of: null, onboarding: true, password_login: false } });
  await p.open({ anew: true });
  out.gone = p.view();
  p.type({ 'auth-user': 'second', 'auth-pass': 'lanterns amber ford seven', 'auth-setup': 'AAAA-AAAA' });
  await p.press('auth-gate-submit');
  out.goneSent = p.g.made;

  // the records name an identity: its pair, or another asked about later
  p = page({ status: { ...base, identity_missing: true } });
  await p.open({ anew: true });
  out.missing = p.view();
  // a launcher's node, and a node whose account has its key
  for (const [name, more] of [['window', { begin_anew: 'window', launcher: true }], ['ready', { begin_anew: null }]]) {
    p = page({ status: { ...base, ...more }, token: null });
    await settle();
    out[name] = p.view();
  }

  // Profile's row, as written
  p = page({ status: base });
  await p.g.Sautium.auth.status();
  Object.assign(p.g, { escapeHtml: s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;'), PROFILE_ICONS: { chev: '' } });
  out.rows = vm.runInContext(`(() => { ${input.row}
    return [{ begin_anew: 'code', password_login: true }, { begin_anew: 'window', password_login: true },
            { begin_anew: null, password_login: true }, { begin_anew: 'code', password_login: false }, null]
      .map(st => { const box = document.createElement('div'); box.innerHTML = accountAnewRowHTML(st);
                   return { door: !!box.querySelector('[data-action="account-anew"]'),
                            text: box.textContent.replace(/\\s+/g, ' ').trim() }; }); })()`, p.g);
  process.stdout.write(JSON.stringify(out), () => process.exit(0));
})().catch(e => { console.error(e && e.stack || e); process.exit(1); });
"""


def _between(start: str, end: str) -> str:
    at = SHELL.index(start)
    return SHELL[at:SHELL.index(end, at)]


@pytest.fixture(scope="module")
def page():
    row = _between("  function anewWords(at)", "\n  async function askAboutTheKey(") + _between(
        "  const KEY_TO_COME", "\n  async function _refreshEmailRow(")
    status = {"password_login": True, "key": "deriving", "key_here": True, "onboarding": False, "begin_anew": "code",
              "begin_anew_of": "the first account", "identity_missing": False, "username": "first", "launcher": False, "words": setup_words.page_words(False)}
    proc = subprocess.run([NODE, "-e", DRIVER, str(REPO / "tests" / "dom_page.js"), str(STATIC / "sha256.js"),
                           str(STATIC / "auth.js")], input=json.dumps({"status": status, "row": row}),
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


WHY = setup_words.ANEW_WHY.format(username="first")


def test_the_sign_in_names_the_way_out_and_the_form_says_what_goes_before_the_press(page):
    assert page["signIn"]["title"] == "Sign in" and page["signIn"]["lost"] and not page["signIn"]["back"]
    assert setup_words.ANEW_LOST in page["signIn"]["said"]
    form = page["form"]
    assert form["title"] == "Start the account over" and form["submit"] == "Start over"
    assert form["msg"] == f"{WHY}{setup_words.ANEW_STAYS}{setup_words.ANEW_GOES}"
    assert form["fields"] == ["auth-user", "auth-pass", "auth-setup", "auth-email"]
    assert form["back"] and not form["single"]
    assert page["backAtSignIn"] == {"reloads": 1}          # the sign-in, of the account the node holds by now


def test_the_form_names_the_account_it_replaces(page):
    """The one the person was told goes, never one made since."""
    assert page["sent"] == {"made": [["second", "lanterns amber ford seven", "AAAA-AAAA", False, "",
                                      "the first account"]], "reloads": 1}


def test_an_account_taken_back_meanwhile_is_a_first_run(page):
    assert page["gone"]["title"] == "Set up Sautium" and page["gone"]["submit"] == "Create account"
    assert not page["gone"]["back"] and setup_words.ANEW_STAYS not in page["gone"]["msg"]
    assert page["goneSent"] == [["second", "lanterns amber ford seven", "AAAA-AAAA", False, "", ""]]


def test_over_a_signed_in_page_back_leaves_it_as_it_was(page):
    assert page["over"] == page["form"] and page["left"] == {"gate": False, "reloads": 0}
    assert page["dead"] == {"reloads": 1}


def test_a_key_made_meanwhile_keeps_the_account_in_words(page):
    late = page["late"]
    assert late["msg"] == setup_words.ANEW_TOO_LATE.format(username="first")
    assert late["fields"] == [] and late["submit"] is None and late["back"] and page["lateSent"] == 0
    assert page["meanwhile"]["msg"] == "The account's key was finished meanwhile" and page["meanwhile"]["back"]


def test_records_of_a_lost_identity_are_named_beside_it(page):
    missing = page["missing"]
    assert missing["title"] == setup_words.ANEW_TITLE and missing["msg"].endswith(setup_words.ANEW_NAMED)
    assert missing["fields"] == ["auth-user", "auth-pass", "auth-setup"]


def test_a_launchers_node_says_where_and_a_made_key_says_nothing(page):
    assert not page["window"]["lost"] and page["window"]["said"].endswith(
        f"{setup_words.ANEW_LOST} {setup_words.ANEW_IN_WINDOW}")
    assert not page["ready"]["lost"] and "Password lost?" not in page["ready"]["said"]


def test_profile_has_it_while_the_account_has_no_key(page):
    code, window, ready, passwordless, unread = page["rows"]
    assert code["door"] and code["text"] == f"Password lost? Start over {setup_words.ANEW_CAN}"
    assert not window["door"] and window["text"] == f"{setup_words.ANEW_LOST} {setup_words.ANEW_IN_WINDOW}"
    assert ready == passwordless == unread == {"door": False, "text": ""}
