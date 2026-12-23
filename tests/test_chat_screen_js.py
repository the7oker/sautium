"""An open chat (B-586): what is typed stays until the node has it, whichever
screen of the chat is up when the answer comes, a reader of old messages is
told only of what lies below him, and every connect reads the thread anew.

backend/static/app-shell.js's renderChatThread under Node, run as written on
the suite's small DOM, against a node that answers when the test says so.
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

SOURCE = (REPO_ROOT / "backend" / "static" / "app-shell.js").read_text(encoding="utf-8")
PAGE = REPO_ROOT / "tests" / "dom_page.js"


def _block(head: str, end: str = "\n  }\n") -> str:
    start = SOURCE.index(f"\n  {head}") + 1
    return SOURCE[start:SOURCE.index(end, start) + len(end)]


CODE = "\n".join((
    _block("const typedHere = {", "\n  };\n"), _block("function fieldLimit("), _block("function httpError("),
    _block("function unreachableCopy("), _block("function unansweredWords("), _block("function cameTooLate("),
    _block("const CAME_TOO_LATE", ";\n"), _block("async function refusalWords("), _block("async function onceInFlight("),
    _block("function tsStampLabel("), _block("const MESSAGE_STATE_LINE", ";\n"), _block("const SUPPORT_WAIT_LINE", ";\n"),
    _block("function renderThreadHTML("), _block("const THREAD_PAGE", ";\n"), _block("const MESSAGE_MAX", ";\n"),
    _block("function threadShown("), _block("async function renderChatThread(")))

DRIVER = r"""
'use strict';
const { Window, Ev } = require(process.argv[process.argv.length - 1]);
const Event = Ev;                     // the small page's own
const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const window = new Window({ innerWidth: 360, innerHeight: 800 });
const document = window.document;
window.Sautium = { auth: { clocksApart: () => null } };
const console = { warn() {}, log() {}, error: globalThis.console.error };
const SVG_BACK_THIN = '', SVG_KEBAB_DOT = '', SVG_LOCK = '', SVG_SEND = '';
const escapeHtml = s => String(s ?? ''), fmtNum = String, navigate = () => {}, openFriendActions = () => {};
const avatarPlaceholder = () => ({ bg: '', initials: '' }), paintChatStatus = () => {};
const nodeIdentity = { line: () => '', wroteWhileWaiting() {} };
const friends = [{ id: 1, chat_key: 'ada', username: 'ada' }, { id: 2, chat_key: 'bo', username: 'bo' }];
const findFriend = async is => friends.find(is) || null;
const toasts = [], notices = { toast: t => toasts.push([t.title, t.text]) };
class ResizeObserver { observe() {} disconnect() {} }
let end = null;                        // the end of the open thread: seen or not, as the browser would say
class IntersectionObserver {
  constructor(cb) { this.cb = cb; end = seen => cb([{ isIntersecting: seen }]); }
  observe() {} disconnect() {}
}
// a message is 50 high, the thread shows 200 of them
const El = Object.getPrototypeOf(document.createElement('div')).constructor;
if (!('value' in El.prototype)) Object.defineProperty(El.prototype, 'value', { get() { return this._value ?? ''; }, set(v) { this._value = String(v); } });
El.prototype.getBoundingClientRect = function () {
  if (!this.dataset.msg) return { top: 0, bottom: 200 };
  const rows = [...document.querySelectorAll('[data-msg]')];
  const top = rows.indexOf(this) * 50 - document.querySelector('#chatThread').scrollTop;
  return { top, bottom: top + 50 };
};
// the node: each request waits until the test answers it
const waits = [];
const fetch = (url, opts = {}) => new Promise((resolve, reject) => {
  if (url.endsWith('/read')) { resolve({ ok: true }); return; }
  waits.push({ to: (opts.method || 'GET') + ' ' + url.replace('/api/p2p/friends/', '').replace(/\?.*/, ''),
               body: opts.body ? JSON.parse(opts.body).content : null,
               ok: data => resolve({ ok: true, json: async () => data }),
               no: (status, detail) => resolve({ ok: false, status, headers: { get: () => null }, json: async () => ({ detail }) }),
               silent: () => reject(Object.assign(new Error('silent'), { nodeSilent: true })) });
});
const settle = async () => { for (let i = 0; i < 12; i++) await new Promise(r => setImmediate(r)); };
const take = to => { const i = waits.findIndex(w => w.to === to); if (i < 0) throw new Error('not asked: ' + to + ' of ' + waits.map(w => w.to)); return waits.splice(i, 1)[0]; };
const msgs = (from, to, extra = {}) => Array.from({ length: to - from + 1 }, (_, i) => ({ id: from + i, direction: 'in', content: 'm' + (from + i), ...extra }));
process.on('unhandledRejection', e => { if (!e.nodeSilent) { console.error(e); process.exit(1); } });
eval(input.code + `
;(async () => {
  const root = document.createElement('div');
  document.body.appendChild(root);
  const field = () => document.querySelector('.chat-input');
  const type = text => { field().value = text; field().dispatchEvent(new Event('input')); };
  const enter = () => document.querySelector('#chatForm').dispatchEvent(Object.assign(new Event('submit'), { preventDefault() {} }));
  const drawn = () => [...document.querySelectorAll('.bubble')].map(b => b.textContent);
  const below = () => document.querySelector('#chatBelow').hidden ? null : document.querySelector('#chatBelow').textContent;
  const open = async (key, id, got) => { renderChatThread(root, key); await settle(); if (got) { take('GET ' + id + '/messages').ok(got); await settle(); } };
  const out = {};

  // a refusal, then a node that does not answer, then its yes
  await open('ada', 1, msgs(1, 3));
  type('hello'); enter(); await settle();
  out.whileAsked = field().value;
  take('POST 1/send').no(422, 'You blocked them.'); await settle();
  out.refused = [field().value, toasts.splice(0)];
  enter(); await settle(); take('POST 1/send').silent(); await settle();
  out.silent = field().value;
  enter(); await settle();
  type('hello, and more');
  take('POST 1/send').ok({}); await settle();
  out.taken = field().value;
  take('GET 1/messages').ok(msgs(1, 4)); await settle();
  out.thread = drawn();
  type('');

  // sent in one chat, another opened before the answer: its messages come, and stay its own
  type('to Ada'); enter(); await settle();
  await open('bo', 2);
  take('POST 1/send').ok({}); await settle();
  out.askedForTheOther = waits.map(w => w.to);
  take('GET 2/messages').ok(msgs(21, 22)); await settle();
  out.other = [drawn(), field().value];

  // sent, left, and the same chat opened again before the answer
  await open('ada', 1, msgs(1, 5));
  type('once'); enter(); await settle();
  await open('bo', 2, msgs(21, 22));
  await open('ada', 1, msgs(1, 5));
  out.again = field().value;
  take('POST 1/send').ok({}); await settle();
  out.againTaken = field().value;
  waits.splice(0);

  // a reader of old messages: at the third of twelve, the end out of sight
  await open('ada', 1, msgs(1, 12));
  const thread = document.querySelector('#chatThread');
  thread.scrollTop = 100; end(false);
  const say = async got => { window.dispatchEvent(new Event('sautium:chat-changed')); await settle();
                             take('GET 1/messages').ok(got); await settle(); };
  const late = { id: 90, direction: 'in', content: 'late' };
  await say([msgs(1, 1)[0], late, ...msgs(2, 12)]);
  out.late = [below(), thread.scrollTop];                      // written long ago: it stands above him
  await say([msgs(1, 1)[0], late, ...msgs(2, 13)]);
  out.below = [below(), thread.scrollTop];
  end(true);
  out.seen = below();

  // the node's first sign and a connect ask again; a screen that was left asks nothing
  window.dispatchEvent(new Event('sautium:reached')); await settle();
  out.sign = waits.splice(0).map(w => w.to);
  root.replaceChildren();
  window.dispatchEvent(new Event('sautium:reached')); window.dispatchEvent(new Event('sautium:chat-changed')); await settle();
  out.left = waits.splice(0).map(w => w.to);
  return out;
})()`).then(out => { process.stdout.write(JSON.stringify(out)); process.exit(0); },
            e => { console.error(e); process.exit(1); });
"""


@pytest.fixture(scope="module")
def out() -> dict:
    proc = subprocess.run([NODE, "-e", DRIVER, str(PAGE)], input=json.dumps({"code": CODE}),
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_a_message_leaves_the_field_when_the_node_has_it(out):
    assert out["whileAsked"] == "hello"
    assert out["refused"] == ["hello", [["Not sent", "You blocked them."]]]
    assert out["silent"] == "hello"
    assert out["taken"] == ", and more"                       # what was typed on meanwhile stays
    assert out["thread"] == ["m1", "m2", "m3", "m4"]


def test_an_answer_to_one_chat_draws_nothing_over_another(out):
    assert out["askedForTheOther"] == ["GET 2/messages"]
    assert out["other"] == [["m21", "m22"], ""]


def test_a_chat_opened_again_before_the_answer_lets_go_of_the_sent_words(out):
    """They were sent once: standing in the field after the node's yes, they
    would be sent again at the next Enter."""
    assert out["again"] == "once" and out["againTaken"] == ""


def test_a_reader_of_old_messages_is_told_of_what_lies_below_him_and_not_moved(out):
    assert out["late"] == [None, 150]                         # one row came above: his own stays where it stood
    assert out["below"] == ["New message ↓", 150]
    assert out["seen"] is None


def test_an_open_chat_reads_again_at_the_nodes_sign_and_a_left_one_does_not(out):
    assert out["sign"] == ["GET 1/messages"]
    assert out["left"] == []


def test_every_connect_says_that_the_chats_may_have_changed():
    """A message that came to a sleeping phone was told to nobody."""
    player = (REPO_ROOT / "backend" / "static" / "player.js").read_text(encoding="utf-8")
    hello = player[player.index("msg.t === 'hello'"):]
    hello = hello[:re.search(r"\n +} else if \(msg\.t", hello).start()]
    assert "new CustomEvent('sautium:chat-changed')" in hello
