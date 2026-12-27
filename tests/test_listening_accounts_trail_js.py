"""The trail to Last.fm and ListenBrainz along its whole path (B-550), under
Node on tests/dom_page.js: app-shell's own `guide`, its puck, the drawer's
markup and Profile's `renderProfile` as written — More tab, the Profile tile,
the label over the block the two accounts share, never one of their rows.

The block stands past the fold on every screen, so Profile's opening is not
the visit: the task is retired when the block's last row is on screen above
what the tab bar covers (the IntersectionObserver the puck's target brings),
once, and the marks of that screen stand until it is drawn again. A phone
turned moves the scroller under the row, and the observer with it. Skipped
where Node is not.
"""

import json
import shutil
import subprocess

import pytest

from tests.conftest import REPO_ROOT

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")

SHELL = (REPO_ROOT / "backend" / "static" / "app-shell.js").read_text(encoding="utf-8")


def _object(name: str) -> str:
    start = SHELL.index(f"\n  const {name} = {{\n") + 1
    return SHELL[start:SHELL.index("\n  };\n", start) + len("\n  };")]


def _function(name: str) -> str:
    at = SHELL.find(f"\n  function {name}(")
    start = (at if at >= 0 else SHELL.index(f"\n  async function {name}(")) + 1
    return SHELL[start:SHELL.index("\n  }\n", start) + len("\n  }")]


CODE = "\n".join([_object("guide"), "const GUIDE_PUCK_ARROW = '<svg></svg>'; const _guidePucks = new Map();",
                  _function("scrollParentOf"), _function("attachGuidePuck"), _function("detachGuidePuck"),
                  _object("moreDrawer"), _function("renderProfile"),
                  "const _sectionSubs = new Map(); const _freshSeq = new Map();", _function("sectionSubs"),
                  _function("claimFresh"), _function("backupLine"), _function("paintBackupLine")])

DRIVER = r"""
'use strict';
const vm = require('node:vm');
const { Window } = require(process.argv[process.argv.length - 1]);
const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const settle = async () => { for (let i = 0; i < 10; i++) await new Promise(r => setImmediate(r)); };

function page({ tasks, lastfm = false }) {
  const win = new Window({ innerWidth: 360, innerHeight: 700 });
  const document = win.document;
  Object.defineProperty(Object.getPrototypeOf(document.createElement('div')), 'isConnected',
                        { get() { return document.contains(this); }, configurable: true });
  document.body.innerHTML = '<nav><button class="nav-tab" data-route="more" data-guide="*"></button></nav><main></main>';
  const posts = [], observers = [], sized = [], layout = { scroller: null, bottom: '71.5px' };
  const node = { tasks, seq: 0 };
  const answer = () => ({ tasks: [...node.tasks], faults: [], seq: ++node.seq, run: 'r1' });
  class IntersectionObserver {
    constructor(cb, opts) { this.cb = cb; this.opts = opts; this.live = true; observers.push(this); }
    observe(el) { this.el = el; }
    disconnect() { this.live = false; }
    see(ratio) { this.cb([{ target: this.el, isIntersecting: ratio > 0, intersectionRatio: ratio }]); }
  }
  const heard = {};         // {the node's word: who on the page listens to it}
  const say = async word => { [...heard[word]].forEach(fn => fn({})); await settle(); };
  const answers = {
    '/api/backup': { job: { running: false }, newest: { at: 'six days ago', size: 7 } },
    '/api/profile': { display_name: 'Olena' }, '/api/p2p/account': { username: 'olena' },
    '/config': { lastfm_username: lastfm ? 'listener' : '', lastfm_authorized: lastfm },
    '/api/profile/scrobbling': { enabled: true }, '/api/profile/listenbrainz': { connected: false },
  };
  win.Sautium = { auth: { status: async () => ({}) } };
  const ctx = {
    window: win, document, console, Map, Set, Promise, JSON, Math, Object, String, parseFloat, encodeURIComponent,
    IntersectionObserver, ResizeObserver: class { constructor(cb) { sized.push(cb); } observe() {} disconnect() {} },
    getComputedStyle: el => ({ overflowY: layout.scroller && el.matches(layout.scroller) ? 'auto' : 'visible',
                               bottom: el.className === 'guide-puck' ? layout.bottom : 'auto' }),
    libraryWake: { onEvent(word, fn) {
      (heard[word] = heard[word] || new Set()).add(fn);
      return { abort: () => heard[word].delete(fn) };
    } },
    fmtRelative: at => at, fmtBytes: n => n + ' GB', siteLink: p => 'https://sautium.net' + p, SITE_PATHS: { home: '/' },
    escapeHtml: s => String(s ?? ''), escapeProfileHtml: s => String(s ?? ''), countryName: () => '',
    PROFILE_ICONS: new Proxy({}, { get: () => '' }), identityCodeHTML: () => '',
    emailRowHTML: () => '<div class="form-row" data-row="email" data-guide="verify_email"></div>',
    accountAnewRowHTML: () => '',
    sectionFrame: (root, title, { head }) => {
      root.innerHTML = `<div class="screen">${head}<div class="body"></div></div>`;
      return root.querySelector('.body');
    },
    paintBody: (body, html) => { body.innerHTML = html; },
    _loadHistoryBlocks() {}, wireIdentityCopy() {}, _refreshEmailRow() {},
    nodeHardware: async () => null,
    fetch: async (url, opts = {}) => {
      if (opts.method === 'POST') {
        posts.push(url);
        node.tasks = node.tasks.filter(t => !url.includes(`/${t}/`));
        return { ok: true, json: async () => answer() };
      }
      return { ok: true, json: async () => url === '/api/settings/guidance' ? answer() : answers[url] };
    },
  };
  vm.createContext(ctx);
  vm.runInContext(input.code + '\nthis.__api = { guide, moreDrawer, renderProfile };', ctx);
  const { guide, moreDrawer, renderProfile } = ctx.__api;
  const drawer = document.createElement('div');
  drawer.innerHTML = moreDrawer._html();
  document.body.appendChild(drawer);
  const main = document.querySelector('main');
  // Every element that wears the mark, as a person names it
  const marked = () => [...document.querySelectorAll('.is-guided')].map(el =>
    el.dataset.route ? `tab ${el.dataset.route}` : el.dataset.go ? `tile ${el.dataset.go}`
      : el.classList.contains('form-row') ? 'row ' + el.querySelector('.form-label').textContent : el.textContent);
  return { document, main, win, heard, say, answers, guide, node, answer, posts, observers, marked, layout, resize: () => sized.forEach(cb => cb()), puck: () => !!document.querySelector('.guide-puck'),
           live: () => observers.filter(o => o.live).length, profile: async () => { await renderProfile(main); await settle(); } };
}

(async () => {
  const out = {};
  const p = page({ tasks: ['listening_accounts'] });
  await p.guide._read();
  out.closed = p.marked();
  await p.profile();
  out.opened = { marked: p.marked(), puck: p.puck(), posts: [...p.posts], watched: p.live(), opts: p.observers[0].opts };
  p.observers[0].see(0);
  p.observers[0].see(0.3);
  await settle();
  out.under_the_bar = [...p.posts];
  p.observers[0].see(0.96);
  await settle();
  out.shown = { marked: p.marked(), puck: p.puck(), posts: [...p.posts], watched: p.live() };
  await p.profile();
  out.again = { marked: p.marked(), puck: p.puck(), posts: p.posts.length, watched: p.live() };

  // an account connected: Profile marks nothing and watches nothing
  const c = page({ tasks: [], lastfm: true });
  await c.guide._read();
  await c.profile();
  out.connected = { marked: c.marked(), puck: c.puck(), posts: c.posts, watched: c.live() };

  // the first scan ends while Profile is open: the marks come to the screen as it stands
  const l = page({ tasks: [] });
  await l.guide._read();
  await l.profile();
  l.node.tasks = ['listening_accounts'];
  l.guide._take(l.answer());
  out.lit_here = { marked: l.marked(), puck: l.puck(), watched: l.live() };
  l.observers[0].see(1);
  await settle();
  out.lit_here.after = [...l.posts, ...l.marked()];

  // a phone opened Profile on its side, in the frame's window, and is turned: the window's body scrolls no more
  const t = page({ tasks: ['listening_accounts'] });
  Object.assign(t.layout, { scroller: '.body', bottom: '16px' });
  await t.guide._read();
  await t.profile();
  const where = o => [o.opts.root ? o.opts.root.className : null, o.opts.rootMargin, o.live];
  t.resize();
  out.turned = { before: t.observers.map(where) };
  Object.assign(t.layout, { scroller: null, bottom: '71.5px' });
  t.resize();
  out.turned.after = t.observers.map(where);
  t.observers[1].see(0.96);
  await settle();
  out.turned.shown = { posts: t.posts, watched: t.live() };

  // a backup made while Profile is open: its row follows the node's word, whoever made it
  const b = page({ tasks: [] });
  await b.profile();
  const row = () => b.document.querySelector('[data-backup-line]').textContent;
  out.backup = { rows: [row()] };
  b.answers['/api/backup'].job.running = true;
  await b.say('backup');
  out.backup.rows.push(row());
  b.answers['/api/backup'] = { job: { running: false }, newest: { at: 'moments ago', size: 8 } };
  await b.say('backup');
  out.backup.rows.push(row());
  b.answers['/api/backup'].newest.at = 'a minute ago';
  await b.say('stream');
  out.backup.rows.push(row());
  await b.profile();                    // drawn again in its place
  out.backup.listeners = [b.heard.backup.size];
  b.main.innerHTML = '';
  b.win.dispatchEvent({ type: 'sautium:route' });
  out.backup.listeners.push(b.heard.backup.size);
  process.stdout.write(JSON.stringify(out));
})().catch(e => { console.error(e); process.exit(1); });
"""


@pytest.fixture(scope="module")
def ran():
    proc = subprocess.run([NODE, "-e", DRIVER, "--", str(REPO_ROOT / "tests" / "dom_page.js")],
                          input=json.dumps({"code": CODE}), capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


SEEN = "/api/settings/guidance/listening_accounts/seen"
PATH = ["tab more", "tile more/profile"]
# The label carries the dot; the block's last row, which wears none (style.css), is where the puck lands
BLOCK = ["Listening services", "row Submit listens"]


def test_the_marks_lead_to_the_block_and_to_neither_account_before_the_other(ran):
    assert ran["closed"] == PATH
    assert sorted(ran["opened"]["marked"]) == sorted(PATH + BLOCK)
    assert ran["opened"]["puck"] is True
    css = (REPO_ROOT / "backend" / "static" / "style.css").read_text(encoding="utf-8")
    assert ".profile-group-label.is-guided::after" in css and ".form-row.is-guided" not in css


def test_the_visit_is_the_block_on_screen_never_profiles_opening(ran):
    assert ran["opened"]["posts"] == [] and ran["opened"]["watched"] == 1
    # above the line the puck rests on, its middle in sight
    assert ran["opened"]["opts"] == {"root": None, "rootMargin": "0px 0px -72px 0px", "threshold": 0.5}
    assert ran["under_the_bar"] == []
    assert ran["shown"]["posts"] == [SEEN] and ran["shown"]["watched"] == 0


def test_the_trail_goes_out_and_the_dot_the_person_followed_stands_until_the_screen_is_drawn_again(ran):
    assert sorted(ran["shown"]["marked"]) == sorted(BLOCK) and ran["shown"]["puck"] is False
    assert ran["again"] == {"marked": [], "puck": False, "posts": 1, "watched": 0}


def test_with_an_account_connected_profile_marks_and_watches_nothing(ran):
    assert ran["connected"] == {"marked": [], "puck": False, "posts": [], "watched": 0}


def test_a_task_lit_while_profile_is_open_marks_the_screen_as_it_stands(ran):
    lit = ran["lit_here"]
    assert sorted(lit["marked"]) == sorted(PATH + BLOCK) and lit["puck"] is True and lit["watched"] == 1
    assert lit["after"] == [SEEN] + BLOCK


def test_a_phone_turned_is_watched_on_the_scroller_it_has_now(ran):
    """The observer kept from the frame's window reads a body that scrolls no
    more, as tall as its content: every row of it counted as on screen, and
    the trail was retired with the block far below the fold."""
    turned = ran["turned"]
    assert turned["before"] == [["body", "0px 0px -16px 0px", True]]       # a resize that moves neither keeps it
    assert turned["after"] == [["body", "0px 0px -16px 0px", False], [None, "0px 0px -72px 0px", True]]
    assert turned["shown"] == {"posts": [SEEN], "watched": 0}


def test_profiles_backup_row_follows_a_backup_made_while_it_is_open(ran):
    """Read once at the page's drawing, it said the age of the backup before
    until the page was opened again (the owner's find of 2026-12-26)."""
    assert ran["backup"]["rows"] == ["six days ago · 7 GB", "running…", "moments ago · 8 GB", "a minute ago · 8 GB"]
    assert ran["backup"]["listeners"] == [1, 0]     # one a drawing, none once the page has left
