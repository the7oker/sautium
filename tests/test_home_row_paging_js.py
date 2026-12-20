"""backend/static/app-shell.js under Node: a Home row goes on as it is
scrolled (B-270 for Listening history; New in my collection before it). The
row's end coming into view is the event — an IntersectionObserver on a
sentinel at the row's end, never a timer — the next page is asked by the
cursor the last one named, its tiles land in front of the sentinel with
nothing already shown drawn again, and the page that names no cursor ends
the row. app-shell.js's own functions, run as written against stand-ins for
the DOM; skipped where Node is not. No browser renders the page here."""

import json
import shutil
import subprocess

import pytest

from tests.conftest import REPO_ROOT

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")

SOURCE = (REPO_ROOT / "backend" / "static" / "app-shell.js").read_text(encoding="utf-8")


def _block(start: str, end: str = "\n  }\n") -> str:
    """The source from the line that begins with `start` through `end`."""
    at = SOURCE.index("\n  " + start) + 1
    return SOURCE[at:SOURCE.index(end, at) + len(end)]


PAGER = "\n".join([
    _block("function _tileRendererFor(kind) {"),
    _block("function appendTilesBeforeSentinel(row, items, kind, sentinel) {"),
    _block("function createPager(endpoint, initialCursor, opts = {}) {"),
    _block("function attachInfiniteScroll(row, endpoint, initialCursor, kind, opts = {}) {"),
]) + r"""
// The row as the page holds it: its children in order, each tile made once.
const made = [];
const node = (name) => ({ name, parentNode: null, setAttribute() {},
                          remove() { const i = row.kids.indexOf(this); if (i >= 0) row.kids.splice(i, 1);
                                     this.parentNode = null; } });
const take = el => (el.frag ? el.kids : [el]).map(k => { k.parentNode = row; return k; });
const row = { kids: [],
              appendChild(el) { this.kids.push(...take(el)); },
              insertBefore(el, ref) { this.kids.splice(this.kids.indexOf(ref), 0, ...take(el)); },
              replaceChildren() { throw new Error('the row was emptied'); },
              set innerHTML(_) { throw new Error('the row was drawn again'); } };
const document = { createElement: tag => { if (tag !== 'div') throw new Error(tag); return node('sentinel'); },
                   createDocumentFragment: () => ({ frag: true, kids: [], appendChild(el) { this.kids.push(el); } }) };
const card = item => { made.push(item.id); return node(item.id); };
const shown = () => row.kids.map(k => k.name);

// The observer is the only trigger: the test says when the row's end is in view.
const observers = [];
class IntersectionObserver {
  constructor(cb, opts) { this.cb = cb; this.opts = opts; this.watched = []; this.live = true; observers.push(this); }
  observe(el) { this.watched.push(el); }
  disconnect() { this.live = false; this.watched = []; }
}
const endInView = () => observers.forEach(o => { if (o.live) o.cb(o.watched.map(t => ({ target: t, isIntersecting: true }))); });

const httpError = resp => new Error('HTTP ' + resp.status);
const asked = [];
let pages = {};
const fetch = url => {
  asked.push(url);
  const before = new URL(url, 'http://node').searchParams.get('before_id');
  return Promise.resolve({ ok: true, json: () => Promise.resolve(pages[before]) });
};
const settle = () => new Promise(r => setTimeout(r, 0));
"""


def _node(script: str):
    out = subprocess.run([NODE, "-e", "'use strict';\n" + PAGER + script], capture_output=True,
                         text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_the_history_row_asks_the_next_page_when_its_end_comes_into_view_and_stops_at_the_last():
    """The first page's two cards stay as drawn; the row's end in view asks
    the page past the cursor the server named, once however often the end
    is seen while it is on its way; the page that names no cursor is the
    last — the sentinel goes, the observer lets go, and nothing more is
    asked."""
    out = _node(r"""
(async () => {
  const steps = {};
  ['s1', 's2'].forEach(id => row.appendChild(card({ id })));
  pages = {
    s2: { sessions: [{ id: 's3' }, { id: 's4' }], next_cursor: { before: '2026-12-01T10:00:00.000001+00:00', before_id: 's4' } },
    s4: { sessions: [{ id: 's5' }], next_cursor: null },
  };
  attachInfiniteScroll(row, '/api/home/listening-history',
    { before: '2026-12-01T11:00:00+00:00', before_id: 's2' }, card);
  steps.attached = { shown: shown(), asked: asked.length, margin: observers[0].opts.rootMargin,
                     root: observers[0].opts.root === row };
  const first = row.kids[0];
  endInView(); endInView();                       // seen twice while the page is on its way
  await settle();
  steps.second = { shown: shown(), asked: asked.slice(), same: row.kids[0] === first };
  endInView();
  await settle();
  steps.last = { shown: shown(), asked: asked.length, live: observers[0].live };
  endInView();
  await settle();
  steps.after = { asked: asked.length };
  console.log(JSON.stringify({ steps, made }));
})();
""")
    steps = out["steps"]
    assert steps["attached"] == {"shown": ["s1", "s2", "sentinel"], "asked": 0,
                                 "margin": "0px 200px 0px 0px", "root": True}
    assert steps["second"]["shown"] == ["s1", "s2", "s3", "s4", "sentinel"]
    assert steps["second"]["same"] is True
    assert steps["second"]["asked"] == [
        "/api/home/listening-history?limit=20&before=2026-12-01T11%3A00%3A00%2B00%3A00&before_id=s2"]
    assert steps["last"] == {"shown": ["s1", "s2", "s3", "s4", "s5"], "asked": 2, "live": False}
    assert steps["after"] == {"asked": 2}
    assert out["made"] == ["s1", "s2", "s3", "s4", "s5"]


def test_a_history_of_one_page_has_no_sentinel_and_asks_nothing():
    out = _node(r"""
row.appendChild(card({ id: 's1' }));
attachInfiniteScroll(row, '/api/home/listening-history', null, card);
console.log(JSON.stringify({ shown: shown(), observers: observers.length, asked: asked.length }));
""")
    assert out == {"shown": ["s1"], "observers": 0, "asked": 0}


def test_the_history_row_pages_by_its_own_cursor_and_draws_its_own_cards():
    """Home's Listening history hands the row its first page's cursor and
    the session card's renderer: the pager reads the route's `sessions`."""
    home = " ".join(_block("async function renderHome(root) {").split())
    assert ("attachInfiniteScroll(histSec.row, '/api/home/listening-history', "
            "data.next_cursor, renderSessionTile);") in home
    assert "data.sessions" in _block("function createPager(endpoint, initialCursor, opts = {}) {")


def test_a_card_gone_on_with_says_when_its_list_was_first_started():
    """B-503: a session card whose list went on after a pause (`continued`)
    says, small, the day it was first started — today and yesterday by name;
    any other card says nothing of it."""
    tile = "\n".join([_block("function escapeHtml(s) {"), _block("function fmtSessionDate(iso) {"),
                      _block("function renderSessionTile(item) {")]) + r"""
const document = { createElement: () => ({ classList: { add() {} }, dataset: {}, addEventListener() {} }) };
const coverPlaceholderColors = () => ({ bg1: '#000', bg2: '#111' });
const coverUrl = () => null;
const notHereWords = () => ({ mark: '' });
const navigateToEntity = () => {};
const day = n => { const d = new Date(); d.setDate(d.getDate() - n); return d.toISOString(); };
const line = item => (renderSessionTile({ id: 'x', title: 'Night Walks', subtitle: 'A', ...item })
                      .innerHTML.match(/<div class="album-started">([^<]*)<\/div>/) || [null, null])[1];
console.log(JSON.stringify([
  line({ continued: true, started_at: day(0) }),
  line({ continued: true, started_at: day(1) }),
  line({ continued: true, started_at: `${new Date().getFullYear() - 1}-06-15T12:00:00Z` }),
  line({ continued: false, started_at: day(3) }),
  line({ started_at: day(3) }),
  new Date().getFullYear() - 1,
]));
"""
    out = subprocess.run([NODE, "-e", "'use strict';\n" + tile], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    *lines, last_year = json.loads(out.stdout)
    assert lines == ["Started today", "Started yesterday", f"Started 15 Jun {last_year}", None, None]
