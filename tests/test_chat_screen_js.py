"""An open chat (B-586): what is typed stays until the node has it, whichever
screen of the chat is up when the answer comes, a reader of old messages is
told only of what lies below him, and every connect reads the thread anew.
The older messages come by themselves as he climbs (B-591), a page at a time,
each asked for by the place it ends at, and the row he reads stands where it
stood: whatever came, went or failed meanwhile.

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
    _block("const CAME_TOO_LATE", ";\n"), _block("async function refusalWords("), _block("async function takenOrSaid("),
    _block("async function onceInFlight("),
    _block("function tsStampLabel("), _block("const MESSAGE_STATE_LINE", ";\n"), _block("const SUPPORT_WAIT_LINE", ";\n"),
    _block("function threadRows("), _block("const THREAD_PAGE", ";\n"), _block("const THREAD_KEPT", ";\n"),
    _block("const MESSAGE_MAX", ";\n"), _block("function threadPage("), _block("async function renderChatThread(")))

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
let resize = null, room = 200;         // the height the thread has
class ResizeObserver { constructor(cb) { resize = to => { room = to; cb(); }; } observe() {} disconnect() {} }
let end = null;                        // the end of the open thread: seen or not, as the browser would say
let near = () => false;                // is its top within a screen of what is in sight: told at every new look
class IntersectionObserver {
  constructor(cb, { rootMargin }) { this.cb = cb; this.top = !!rootMargin; if (!this.top) end = seen => cb([{ isIntersecting: seen }]); }
  observe() { if (this.top) { this.on = true; setImmediate(() => { if (this.on) this.cb([{ isIntersecting: near() }]); }); } }
  unobserve() { this.on = false; } disconnect() { this.on = false; }
}
// a message is 50 high, the thread shows 200 of them, scrolled from its end as the browser counts a reversed column
const El = Object.getPrototypeOf(document.createElement('div')).constructor;
if (!('value' in El.prototype)) Object.defineProperty(El.prototype, 'value', { get() { return this._value ?? ''; }, set(v) { this._value = String(v); } });
let tall = 50;
El.prototype.getBoundingClientRect = function () {
  const row = this.className === 'msg' ? this.querySelector('[data-msg]') : this;
  if (!row || !row.dataset.msg) return { top: 0, bottom: room };
  const rows = [...document.querySelectorAll('[data-msg]')];
  const top = room - (rows.length - rows.indexOf(row)) * tall - document.querySelector('#chatThread').scrollTop;
  return { top, bottom: top + tall };
};
// the node: each request waits until the test answers it
const waits = [];
const fetch = (url, opts = {}) => new Promise((resolve, reject) => {
  if (url.endsWith('/read')) { resolve({ ok: true }); return; }
  const one = { to: (opts.method || 'GET') + ' ' + url.replace('/api/p2p/friends/', '').replace(/\?.*/, ''),
               body: opts.body ? JSON.parse(opts.body).content : null, asked: Object.fromEntries(new URLSearchParams(url.split('?')[1])),
               ok: data => resolve({ ok: true, json: async () => data }),
               no: (status, detail) => resolve({ ok: false, status, headers: { get: () => null }, json: async () => ({ detail }) }),
               silent: () => reject(Object.assign(new Error('silent'), { nodeSilent: true })) };
  waits.push(one);
  if (opts.signal) opts.signal.addEventListener('abort', () => { one.gone = true; reject(new Error('aborted')); });
});
// What the node would say of `thread`, its messages oldest first (routers/p2p.py get_messages)
const page = (thread, { limit, before, since }) => {
  const place = key => { const [at, id] = key.split('|').map(Number); return m => m.at - at || m.id - id; };
  if (since !== undefined) return since ? thread.filter(m => place(since)(m) >= 0) : thread;
  return (before ? thread.filter(m => place(before)(m) < 0) : thread).slice(-limit);
};
const settle = async () => { for (let i = 0; i < 12; i++) await new Promise(r => setImmediate(r)); };
const take = to => { const i = waits.findIndex(w => w.to === to); if (i < 0) throw new Error('not asked: ' + to + ' of ' + waits.map(w => w.to)); return waits.splice(i, 1)[0]; };
const msgs = (from, to, extra = {}) => Array.from({ length: to - from + 1 }, (_, i) => ({ id: from + i, at: from + i, key: `${from + i}|${from + i}`, direction: 'in', content: 'm' + (from + i), ...extra }));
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
  const thread = () => document.querySelector('#chatThread');
  const scroll = to => { thread().scrollTop = to; thread().dispatchEvent(new Event('scroll')); };
  const read = () => { const row = [...document.querySelectorAll('[data-msg]')].find(r => r.getBoundingClientRect().bottom > 0); return [row.dataset.msg, row.getBoundingClientRect().top]; };
  scroll(-300); end(false);
  const say = async got => { window.dispatchEvent(new Event('sautium:chat-changed')); await settle();
                             const w = take('GET 1/messages'); w.ok(Array.isArray(got) ? got : got(w.asked)); await settle(); return w.asked; };
  const late = { id: 90, at: 1.5, key: '1.5|90', direction: 'in', content: 'late' };
  out.reads = [read()];
  await say([msgs(1, 1)[0], late, ...msgs(2, 12)]);
  out.late = [below(), read()];                                // written long ago: it stands above him
  await say([msgs(1, 1)[0], late, ...msgs(2, 13)]);
  out.below = [below(), read()];
  resize(170);                                                 // the field grew two lines: from below
  out.room = read();
  resize(200);
  tall = 30; resize(200);                                      // the phone on its side: every message lower
  out.turned = read();
  tall = 50; resize(200);
  out.turned.push(...read());
  end(true);
  out.seen = below();

  // a long thread: it opens on its newest page, and the older ones come as he climbs
  let long = msgs(1, 260);
  const answer = async w => { w ? waits.splice(waits.indexOf(w), 1) : w = take('GET 1/messages');
                              w.ok(page(long, w.asked)); await settle(); return w.asked; };
  await open('ada', 1);
  out.opening = [await answer(), drawn().length, drawn()[0], waits.length];
  near = () => true; end(false);
  scroll(-(50 * 50 - 200));                                    // at the very top of what there is
  const top = () => { waits.splice(0); window.dispatchEvent(new Event('sautium:chat-changed')); };
  top(); await settle(); out.anew = await answer();            // any change says again where the top is
  const before = read(), kept = document.querySelector('[data-msg="211"]').parentElement;
  near = () => false;                                          // the next page is no nearer than a screen
  out.climbed = [await answer(), before, read(), drawn().length, drawn()[0], waits.length,
                 kept === document.querySelector('[data-msg="211"]').parentElement];

  // the place a page is asked from goes, and a message comes, while it is on its way
  near = () => true; top(); await settle(); await answer();
  const older = take('GET 1/messages');
  long = long.filter(m => m.id !== 161 && m.id !== 160).concat(msgs(261, 262));
  window.dispatchEvent(new Event('sautium:chat-changed')); await settle();
  const reading = read();
  await answer();
  older.ok(page(long, older.asked)); near = () => false; await settle();
  out.meanwhile = [older.asked.before, reading, read(), below(), drawn()[0]];
  near = () => true; top(); await settle(); await answer(); near = () => false; await answer();
  out.whole = drawn().join() === long.slice(-drawn().length).map(m => m.content).join();
  out.shownNow = drawn().length;

  // a burst no page would hold, and none of it lost: he is told how many
  long = long.concat(msgs(263, 700));
  const at = read(); top(); await settle(); await answer();
  out.burst = [at, read(), below(), drawn().join() === long.slice(-drawn().length).map(m => m.content).join()];

  // a page that did not come is said, and asked for again at the node's first sign
  const line = () => !document.querySelector('#chatOlder').hidden;
  near = () => true; top(); await settle(); await answer();
  out.line = [line()];
  take('GET 1/messages').silent(); await settle();
  out.line.push(line(), waits.length);                         // asked for once, no more by itself
  window.dispatchEvent(new Event('sautium:reached')); await settle(); await answer();
  out.line.push(line(), waits.length);
  // one still waiting on a dead link when the node is heard again is let go for one that can come
  const dead = waits.at(-1);
  window.dispatchEvent(new Event('sautium:reached')); await settle();
  out.dead = [dead.gone]; waits.splice(waits.indexOf(dead), 1);
  await answer(); near = () => false;
  // and at a connection anew, which a phone that slept wakes to with no word of an outage; a change of another chat's lets it be
  const slept = waits.at(-1), changed = detail => { window.dispatchEvent(Object.assign(new Event('sautium:chat-changed'), { detail })); };
  changed(); await settle(); await answer(waits.at(-1)); out.dead.push(!!slept.gone);
  near = () => true; changed({ connected: true }); await settle();
  out.dead.push(slept.gone); waits.splice(waits.indexOf(slept), 1);
  await answer(); near = () => false; await answer();
  out.dead.push(line(), drawn()[0]);

  // back at the end: what is far above is let go at the next change, and read again on the way up
  const whole = () => drawn().join() === long.slice(-drawn().length).map(m => m.content).join();
  scroll(0); end(true); top(); await settle();
  const much = drawn().length;
  take('GET 1/messages').silent(); await settle();             // the read did not come: nothing is let go
  out.kept = [drawn().length === much];
  near = () => true; top(); await settle(); take('GET 1/messages').silent(); await settle(); near = () => false;
  await answer(); out.kept.push(drawn().length === much + 50, whole());        // and the next page joins the whole of it
  // up again while the read is on its way, past what it covers: he keeps what he sees, and it is read too
  top(); await settle(); const slow = waits.at(-1); end(false); scroll(-(drawn().length * 50 - 700));
  const sees = read(); await answer(slow);
  out.slow = [slow.asked, sees, read(), waits.map(w => w.asked), whole()]; await answer(); out.slow.push(read(), whole(), waits.length);
  scroll(0); end(true); top(); await settle();
  out.letGo = [await answer(), drawn().length, thread().scrollTop];
  near = () => true; top(); await settle(); await answer(); near = () => false; await answer();
  out.letGo.push(drawn()[0], drawn().length);

  // up to the first message; from there the thread is read whole, for one written before all of it
  end(false); near = () => true; top(); await settle(); await answer();
  while (waits.length) await answer();
  out.first = [drawn().length === long.length, line()];
  scroll(-(drawn().length * 50 - 200));
  top(); await settle(); out.first.push(waits[0].asked); await answer();
  out.first.push(waits.length);

  // left in the middle of a page
  await open('ada', 1); near = () => true; await answer();
  const leaving = waits.at(-1);
  root.replaceChildren(); window.dispatchEvent(new Event('sautium:route')); await settle();
  out.leaving = leaving.gone; waits.splice(0); near = () => false;

  await open('ada', 1, msgs(1, 5));
  // the node's first sign and a connect ask again; a screen that was left asks nothing
  window.dispatchEvent(new Event('sautium:reached')); await settle();
  out.sign = waits.splice(0).map(w => w.to);
  root.replaceChildren();
  window.dispatchEvent(new Event('sautium:reached')); window.dispatchEvent(new Event('sautium:chat-changed')); await settle();
  out.left = waits.splice(0).map(w => w.to);
  return out;
})()`).then(out => process.stdout.write(JSON.stringify(out), () => process.exit(0)),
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
    assert out["reads"] == [["3", 0]]
    assert out["late"] == [None, ["3", 0]]                    # one row came above: his own stays where it stood
    assert out["below"] == ["New message ↓", ["3", 0]]
    assert out["room"] == ["3", 0]                            # and where the room under him shrinks
    assert out["turned"] == ["3", 0, "3", 0]                  # and where every line under him is another
    assert out["seen"] is None


def test_the_older_messages_come_by_themselves_and_move_nothing(out):
    assert out["opening"] == [{"limit": "51"}, 50, "m211", 0]
    assert out["anew"] == {"since": "211|211"}               # the stretch from its oldest on, by its place
    asked, before, after, rows, first, waiting, same = out["climbed"]
    assert asked == {"limit": "51", "before": "211|211"}
    assert before == after == ["211", 0] and (rows, first, waiting) == (100, "m161", 0)
    assert same                                               # the messages there are not drawn anew


def test_what_comes_and_goes_while_a_page_is_on_its_way_leaves_no_hole(out):
    asked, before, after, below, first = out["meanwhile"]
    assert asked == "161|161" and before == after
    assert below == "2 new messages ↓"
    assert first == "m162"                                    # its place went: the page is asked for from the new one
    assert out["whole"] and out["shownNow"] == 151
    at, after, below, whole = out["burst"]
    assert at == after and below == "440 new messages ↓" and whole


def test_older_messages_that_did_not_come_are_said_and_come_with_the_node(out):
    assert out["line"] == [False, True, 0, True, 1]
    assert out["dead"] == [True, False, True, False, "m60"]


def test_what_is_drawn_is_the_whole_of_what_the_page_holds(out):
    """What is far above him goes as an answer is drawn, never before it: a
    read that failed, or one he climbed past, would leave rows on the screen
    that the page no longer held, and the next page threw him off them."""
    assert out["kept"] == [True, True, True]
    asked, before, after, again, held, last, whole, waiting = out["slow"]
    assert before == after == last and held and whole and waiting == 0
    assert len(again) == 1 and int(again[0]["since"].split("|")[0]) < int(asked["since"].split("|")[0])


def test_a_climbed_thread_is_not_read_whole_at_every_change(out):
    asked, rows, scroll, first, again = out["letGo"]
    assert asked == {"since": "497|497"} and (rows, scroll) == (204, 0)
    assert (first, again) == ("m447", 254)


def test_a_thread_shown_from_its_first_message_is_read_whole(out):
    whole, line, asked, waiting = out["first"]
    assert whole and not line and asked == {"since": ""} and waiting == 0
    assert out["leaving"] is True


def test_an_open_chat_reads_again_at_the_nodes_sign_and_a_left_one_does_not(out):
    assert out["sign"] == ["GET 1/messages"]
    assert out["left"] == []


def test_every_connect_says_that_the_chats_may_have_changed():
    """A message that came to a sleeping phone was told to nobody."""
    player = (REPO_ROOT / "backend" / "static" / "player.js").read_text(encoding="utf-8")
    hello = player[player.index("msg.t === 'hello'"):]
    hello = hello[:re.search(r"\n +} else if \(msg\.t", hello).start()]
    assert "new CustomEvent('sautium:chat-changed', { detail: { connected: true } })" in hello
