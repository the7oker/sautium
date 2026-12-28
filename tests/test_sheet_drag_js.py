"""A drag down dismisses Now Playing and the More drawer on a touch screen
(SWIPE-SHEETS-1, B-418), run under Node on a page that runs app-shell's sheets
as written (tests/dom_page.js, B-242): the drawer's `moreDrawer` and Now
Playing's `sheet` objects with `sheetDrag`, the nav's highlight and the
assistant button's rule, against the markup of index.html and the drawer's
own. A finger is delivered as Chrome and WebKit deliver one, and the browser's
own pan starts where nobody refused it and style.css lets it.

What it holds: the drawer opens and closes by each of its ways; a drag
leaves past a quarter of the sheet's visible height or at a downward fling,
through the sheet's own close, and springs back otherwise; scrolling wins in a
list scrolled off its top, the header zone does not wait for it; a control that
drags keeps its drag; a mouse drags nothing; a settle ends at its
transitionend, never sooner; and the stylesheet gives the browser no pan where
the sheet takes the drag.

The sheets that draw a handle leave by the same drag (SHEETS-DRAG-1, B-450,
the owner's answers of 2026-12-15), each built by its own opener as written:
a form drops what was typed and its field keeps its drag, the Add gear sheet
hides, a picker answers no pick, a name's card and the Backup sheet leave by
their own close; the data terms' drag is Not now while they ask — the button's
own answer, the sheet away until the node takes it — and a close once they
are accepted; the identity sheet's is its ×. Sort albums by and Pick variant
draw no handle, and on the tablet no card does, while they still drag.
Skipped where Node is not."""

import json
import re
import shutil
import subprocess

import pytest

from tests.conftest import REPO_ROOT

NODE = shutil.which("node")
STATIC = REPO_ROOT / "backend" / "static"
SHELL = (STATIC / "app-shell.js").read_text(encoding="utf-8")
INDEX = (STATIC / "index.html").read_text(encoding="utf-8")
CSS = re.sub(r"/\*.*?\*/", "", (STATIC / "style.css").read_text(encoding="utf-8"), flags=re.S)


def _between(src: str, start: str, end: str) -> str:
    at = src.index(start)
    return src[at:src.index(end, at)]


def _object(name: str) -> str:
    start = SHELL.index(f"\n  const {name} = {{\n") + 1
    return SHELL[start:SHELL.index("\n  };\n", start) + len("\n  };")]


def _function(head: str) -> str:
    at = SHELL.find(f"\n  function {head}(")
    start = (at if at >= 0 else SHELL.index(f"\n  async function {head}(")) + 1
    return SHELL[start:SHELL.index("\n  }\n", start) + len("\n  }")]


def _blocks(css: str):
    """The stylesheet's top-level blocks as (prelude, body), a media block's body unparsed."""
    out, depth, start, head = [], 0, 0, ""
    for i, ch in enumerate(css):
        if ch == "{":
            if depth == 0:
                head, start = css[start:i].strip(), i + 1
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                out.append((head, css[start:i]))
                start = i + 1
    return out


def _rules(css: str, media: str | None = None) -> dict:
    """Each selector's declarations, merged over its rules at the top level or in the media blocks named."""
    out = {}
    for head, body in _blocks(css):
        if head.startswith("@"):
            if media and head == f"@media {media}":
                for selector, decls in _rules(body).items():
                    out.setdefault(selector, {}).update(decls)
            continue
        if media is None and not head.startswith(":root:has("):
            decls = {k.strip(): v.strip() for k, v in (d.split(":", 1) for d in body.split(";") if ":" in d)}
            for selector in head.split(","):
                out.setdefault(selector.strip(), {}).update(decls)
    return out


def _no_pan(media: str | None = None) -> list:
    """The selectors that give the browser no pan: the phone's, or with a media block's rules over them."""
    rules = _rules(CSS)
    for selector, decls in (_rules(CSS, media) if media else {}).items():
        rules.setdefault(selector, {}).update(decls)
    return [s for s, d in rules.items() if d.get("touch-action") in ("none", "pinch-zoom")]


TABLET = "(min-width: 600px)"

DRIVER = r"""
'use strict';
const vm = require('node:vm');
const { Window, Ev, finger } = require(process.argv[process.argv.length - 1]);
const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));

// The shell's code as written, cut by the test: sheetDrag, the two sheets'
// objects, the nav's highlight and the assistant button's rule
const CODE = input.code;
function page({ width = 360, height = 800, panNone = input.panNone } = {}) {
  const win = new Window({ innerWidth: width, innerHeight: height });
  const document = win.document;
  document.body.innerHTML = `
    <nav class="bottom-nav"><button class="nav-tab" data-route="home"></button><button class="nav-tab" data-route="more"></button></nav>
    <button id="aiFab" class="ai-fab"></button>` + input.npMarkup;
  const navigated = [], seeks = [];
  const ctx = {
    window: win, document, console,
    escapeHtml: s => String(s).replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`),
    escapeProfileHtml: s => String(s),
    siteLink: p => 'https://sautium.net' + p, SITE_PATHS: { home: '/' },
    navigate: h => navigated.push(h), navigateToEntity: (k, id) => navigated.push(k + '/' + id),
    parseHash: () => 'home', currentRoute: 'home',
    ENTITY_KINDS: new Set(['artist', 'album', 'release-group', 'chat', 'genre', 'session']),
    _aiProviderCount: 1, ai: { isOpen: false }, _windowRoot: null,
    hqpHere: { hear() {}, read() {} }, hqpHereState: () => null, supplyWeak: () => false, _hardware: null,
    dumpsOffered: () => false, nodeDatabases: async () => null, nodeHardware: async () => null,
    notices: { list: () => [], get: () => null, toast() {} },
    guide: { paint() {} },
    fetch: async () => ({ ok: false }),
    modalIsOpen: () => false, onceInFlight() {}, queue: { show() {} },
    openQueueConfirm() {}, closeQueueConfirm() {}, reportPlaybackResult: async () => {},
    reportOutputUnavailable: async () => {}, coverPlaceholderColors: () => ({ bg1: '', bg2: '' }),
    paintCoverImg() {},
    ResizeObserver: class { observe() {} },     // no layout here: no size changes to report
  };
  win.playerSeek = pos => new Promise(done => { seeks.push(pos); seeks.answer = ok => done({ ok }); });
  vm.createContext(ctx);
  vm.runInContext(CODE + '\nthis.__more = moreDrawer; this.__np = sheet; this.__fab = updateFabVisibility;', ctx);
  return { win, document, ctx, navigated, seeks, more: ctx.__more, np: ctx.__np,
           finger: (el, x, y, o = {}) => finger(win, el, x, y, { panNone, ...o }) };
}

// A finger from (x, y0) down to y1 in `steps` frames of `ms`, lifted `hold` ms after its last move
function drag(p, el, y0, y1, { steps = 10, ms = 16, hold = 16, x = 100, dx = 0, type = 'touch' } = {}) {
  const f = p.finger(el, x, y0, { type });
  for (let i = 1; i <= steps; i++) f.move(x + dx * i / steps, y0 + (y1 - y0) * i / steps, ms);
  f.up(hold);
  return f;
}
const more = p => {
  p.more.open();
  const q = s => p.document.querySelector(s);
  q('.more-overlay .drawer')._rect = { y: 360, height: 400 };      // a quarter: 100
  q('.more-list')._scrollMax = 120;
  const m = { overlay: p.more.el, drawer: q('.more-overlay .drawer'), list: q('.more-list'),
              row: q('.more-row'), title: q('.drawer-title-row'), tile: q('.more-tile') };
  m.drawn = () => drawn(m.drawer, m.overlay);
  return m;
};
// What a sheet shows: open or not (its overlay's [hidden]), its classes, the finger's offset
const drawn = (el, box = el) => ({ open: !box.hidden, classes: el.className, offset: el.style.getPropertyValue('--sheet-drag') });
const out = {};

// -- the drawer's ways to open and close, as written
{
  const p = page();
  const fab = p.document.getElementById('aiFab');
  const tab = p.document.querySelector('.nav-tab[data-route="more"]');
  const ways = {};
  for (const [way, sel] of [['scrim', '.more-scrim'], ['handle', '.drawer-handle'], ['close', '.drawer-close']]) {
    p.more.open();
    const opened = { overlay: !p.more.el.hidden, isOpen: p.more.isOpen, tab: tab.getAttribute('aria-current'), fab: !fab.hidden };
    p.more.el.querySelector(sel).click();
    ways[way] = { opened, closed: { overlay: !p.more.el.hidden, isOpen: p.more.isOpen,
                                    tab: tab.getAttribute('aria-current'), fab: !fab.hidden } };
  }
  p.more.open();
  p.more.el.querySelector('[data-go="more/network"]').click();
  ways.row = { overlay: !p.more.el.hidden, navigated: p.navigated };
  p.more.toggle(); const toggledOpen = p.more.isOpen; p.more.toggle();
  ways.toggle = [toggledOpen, p.more.isOpen];
  out.ways = ways;
}

// -- the thresholds, on the drawer's list at its top (a quarter: 100 px)
{
  const cases = {
    'slow to 96, rested': { y1: 96, steps: 24, hold: 200 },
    'slow to 104, rested': { y1: 104, steps: 26, hold: 200 },
    'a flick of 40': { y1: 40, steps: 3, ms: 16 },
    'a flick of 40, rested': { y1: 40, steps: 3, ms: 16, hold: 200 },
    'a slow 40': { y1: 40, steps: 12, ms: 33 },
    'to 160, then flung back up': null,
    'on the header to 104': { y1: 104, steps: 26, hold: 200, on: 'title' },
  };
  out.thresholds = {};
  for (const [name, c] of Object.entries(cases)) {
    const p = page();
    const m = more(p);
    if (c === null) {
      const f = p.finger(m.row, 100, 420);
      for (let i = 1; i <= 20; i++) f.move(100, 420 + i * 10, 16);
      for (let i = 1; i <= 3; i++) f.move(100, 620 - i * 25, 16);
      f.up(8);
    } else {
      drag(p, c.on === 'title' ? m.title : m.row, 420, 420 + c.y1, c);
    }
    out.thresholds[name] = { ...m.drawn(), dismissed: !p.more.isOpen };
  }
}

// -- scrolling wins in a list scrolled off its top; the header does not wait for it
{
  const p = page();
  const m = more(p);
  m.list.scrollTop = 40;
  const f = drag(p, m.tile, 420, 520, { steps: 10 });
  out.scrolled = { panned: f.panning, scrollTop: m.list.scrollTop, ...m.drawn(), isOpen: p.more.isOpen };
  m.list.scrollTop = 40;
  drag(p, m.title, 380, 520, { steps: 14 });
  out.scrolledHeader = { scrollTop: m.list.scrollTop, isOpen: p.more.isOpen };
}

// -- on the content only a drag that starts down is the sheet's; the header's either way
{
  const p = page();
  const m = more(p);
  const up = drag(p, m.tile, 520, 420, { steps: 10 });
  out.contentUp = { panned: up.panning, scrollTop: m.list.scrollTop, ...m.drawn(), isOpen: p.more.isOpen };
  m.list.scrollTop = 0;
  const side = drag(p, m.tile, 420, 430, { steps: 10, dx: 80 });
  out.contentSideways = { panned: side.panning, ...m.drawn(), isOpen: p.more.isOpen };
  const headerUp = p.finger(m.title, 100, 380);
  const prevented = [];
  for (let i = 1; i <= 8; i++) {
    const seen = [];
    const spy = e => seen.push(e.defaultPrevented);
    p.document.addEventListener('touchmove', spy);
    headerUp.move(100, 380 - i * 4, 16);
    p.document.removeEventListener('touchmove', spy);
    prevented.push(seen[0]);
  }
  headerUp.up();
  out.headerUp = { prevented, ...m.drawn(), isOpen: p.more.isOpen };
}

// -- the browser is refused only the moves the sheet took: none under the claim
{
  const p = page();
  const m = more(p);
  const f = p.finger(m.row, 100, 420);
  const prevented = [];
  for (const y of [422, 424, 427, 440, 470]) {
    const seen = [];
    const spy = e => seen.push(e.defaultPrevented);
    p.document.addEventListener('touchmove', spy);
    f.move(100, y, 16);
    p.document.removeEventListener('touchmove', spy);
    prevented.push(seen[0]);
  }
  out.claim = { prevented, panned: f.panning, mid: m.drawn() };
  f.up();
}

// -- a mouse drags nothing; a pointer cancelled mid-drag springs back
{
  const p = page();
  const m = more(p);
  drag(p, m.title, 380, 600, { type: 'mouse' });
  out.mouse = { ...m.drawn(), isOpen: p.more.isOpen };
  const f = p.finger(m.title, 100, 380);
  for (let i = 1; i <= 8; i++) f.move(100, 380 + i * 20, 16);
  const mid = m.drawn();
  f.cancel();
  out.cancelled = { mid, after: m.drawn(), isOpen: p.more.isOpen };
}

// -- Now Playing: its cover at the top leaves by its own hide; its seek bar keeps its drag
{
  const p = page();
  const npEl = p.document.getElementById('npSheet');
  const fab = p.document.getElementById('aiFab');
  p.np.init();
  p.np.show();
  npEl._scrollMax = 650;
  p.document.querySelector('.np-screen')._rect = { height: 1450 };    // taller than the screen: a quarter of 800
  const cover = p.document.querySelector('.np-cover-wrap');
  const bar = p.document.getElementById('npProgressTrack');
  bar._rect = { x: 16, y: 600, width: 328, height: 3 };
  const shown = { open: !npEl.hidden, fab: !fab.hidden };

  p.np._trackLength = 300;     // a track whose length is known: the scrub takes the pointer itself
  drag(p, bar, 601, 901, { steps: 20, x: 180 });
  const scrub = { ...drawn(npEl), isOpen: p.np.isOpen, seeks: p.seeks.slice() };
  p.np._trackLength = 0;       // nothing to scrub: the bar's handler lets the pointer pass, the sheet still leaves it
  drag(p, bar, 601, 901, { steps: 20, x: 180 });
  const idleBar = { ...drawn(npEl), isOpen: p.np.isOpen };

  npEl.scrollTop = 300;
  const scrolled = drag(p, cover, 300, 600, { steps: 20 });
  const scrolledOut = { panned: scrolled.panning, scrollTop: npEl.scrollTop, isOpen: p.np.isOpen };
  npEl.scrollTop = 0;
  drag(p, cover, 200, 420, { steps: 22, hold: 150 });
  out.np = { shown, scrub, idleBar, scrolled: scrolledOut,
             dismissed: { ...drawn(npEl), isOpen: p.np.isOpen, fab: !fab.hidden } };
}

// -- a node that is not heard: the player stands as it last said, and a seek it did not take goes back
{
  const p = page(), { np, document } = p;
  np.init(); np.show();
  document.getElementById('npProgressTrack')._rect = { x: 0, y: 600, width: 300, height: 3 };
  const bar = document.getElementById('npProgressTrack'), id = i => document.getElementById(i);
  const player = () => [id('npTimeCurrent').textContent, id('npTimeTotal').textContent, id('npProgressFill').style.width,
                        id('npPlayPauseSvg').querySelector('path').getAttribute('d').startsWith('M9 5h4v20') ? 'Pause' : 'Play',
                        id('npRadioBtn').getAttribute('data-state')];
  const status = { state: 'playing', length: 300, length_formatted: '05:00', position_formatted: '01:15', progress_percent: 25,
                   radio_mode: true };
  const hear = vm.runInContext(input.listener, Object.assign(p.ctx, { mp: { update() {} }, updatePlayingHighlight() {},
    updateHqpDspReadout() {}, updateHqpLimited() {}, updateHqpProfile() {} }));
  const say = d => hear({ detail: d });
  const seekTo = x => { const f = p.finger(bar, x, 601); f.up(); };
  out.away = (async () => {
    const seen = {};
    say(status); seen.said = player();
    say({ state: 'disconnected' }); seen.away = player();
    seekTo(150); seen.dragged = player();                         // put back at once: nobody would answer it
    p.seeks.answer(false); await null; await null; seen.refused = player();
    say({ ...status, state: 'paused', position_formatted: '01:16', progress_percent: 25.5 }); seen.back = player();
    seekTo(150); seen.ahead = player();                           // drawn ahead of a node that is there
    p.seeks.answer(false); await null; await null; seen.notTaken = player();
    seekTo(150); p.seeks.answer(true); await null; await null; seen.taken = player();
    // two drags in a row: back to where the node has it, never to what the first one drew
    const twice = async (first, second) => { seekTo(60); const one = p.seeks.answer; seekTo(90); const two = p.seeks.answer;
      seen.drawn = player(); one(first); await null; await null; two(second); await null; await null; return player(); };
    seen.bothLost = await twice(false, false);
    seen.secondLost = await twice(true, false);
    seekTo(240); say({ state: 'disconnected' }); seen.onItsWay = player();
    seen.seeks = p.seeks.slice();
    // a start in flight takes no tap — and is not known to be one once the node is not heard
    let taps = 0; p.win.togglePlayPause = () => { taps += 1; };
    say({ ...status, state: 'loading' }); id('npPlayPauseBtn').click(); seen.taps = [taps];
    say({ state: 'disconnected' }); id('npPlayPauseBtn').click(); seen.taps.push(taps);
    return seen;
  })();
}

// -- a section opened from over Now Playing (a toast's way to it) is where the person is: the player leaves
out.section = Object.fromEntries(['phone', 'tablet'].map(mode => {
  const p = page(mode === 'tablet' ? { width: 818 } : {}), { np, document } = p;
  let hash = 'home';
  document.body.appendChild(Object.assign(document.createElement('main'), { id: 'app' }));
  Object.assign(p.ctx, { layoutMode: () => mode, parseHash: () => hash, _windowHash: '', _windowDepth: 0, _windowIntent: 'back',
    _windowLeaving: false, _routeRoot: null, _lastRenderedHash: '', WIDE_WINDOW_ROUTE: /^$/, location: { href: '' },
    history: { state: null, replaceState() {} }, leaveWindow() {}, routes: { home() {}, more() {}, browse() {} } });
  p.win.scrollTo = () => {};
  const go = to => { hash = to; vm.runInContext('mountRoute()', p.ctx); return np.isOpen; };
  np.init(); go('home'); np.show();
  const seen = [go('browse'), go('more/machine')];
  np.show(); seen.push(go('more/machine'));                    // the screen under it read anew
  return [mode, seen];
}));

// -- a settle ends at its transitionend, never sooner
{
  const p = page();
  const m = more(p);
  // the CSS transition the stylesheet runs while the drawer settles: on the drawer's transform
  p.document.animations = (el, opts) => (opts.subtree && el === m.drawer && m.drawer.classList.contains('is-settling')
    ? [{ transitionProperty: 'transform', effect: { target: m.drawer } }] : []);
  const end = (target, propertyName, type = 'transitionend') =>
    target.dispatchEvent(new Ev(type, { bubbles: true, propertyName }));
  drag(p, m.row, 420, 470, { steps: 10, hold: 200 });
  const back = { released: m.drawn() };
  end(m.drawer, 'opacity');
  end(m.tile, 'transform');
  back.others = m.drawn();
  end(m.drawer, 'transform');
  back.ended = m.drawn();

  drag(p, m.row, 420, 620, { steps: 20, hold: 200 });
  const leave = { released: { ...m.drawn(), isOpen: p.more.isOpen } };
  const grabbed = p.finger(m.title, 100, 380);       // a touch while it settles is not a drag
  grabbed.move(100, 420); grabbed.up();
  leave.grabbed = m.drawn();
  end(m.drawer, 'transform');
  leave.ended = { ...m.drawn(), isOpen: p.more.isOpen };

  p.more.open();
  drag(p, m.row, 420, 620, { steps: 20, hold: 200 });
  p.more.open();                                    // opened again while it leaves: the open wins
  const reopened = { ...m.drawn(), isOpen: p.more.isOpen };
  end(m.drawer, 'transform', 'transitioncancel');
  end(m.drawer, 'transform');
  reopened.after = { ...m.drawn(), isOpen: p.more.isOpen };

  drag(p, m.row, 420, 620, { steps: 20, hold: 200 });
  p.more.close();                                   // closed another way while it leaves
  end(m.drawer, 'transform', 'transitioncancel');
  const closedMeanwhile = { ...m.drawn(), isOpen: p.more.isOpen };
  out.settle = { back, leave, reopened, closedMeanwhile };
}

// -- a drag the sheet took is no tap; a tap is, and a click from the keyboard
{
  const p = page();
  const m = more(p);
  const go = m.tile.getAttribute('data-go');
  const f = p.finger(m.tile, 100, 420);
  f.move(100, 424, 16);
  f.move(100, 427, 16);                                 // 7 px: past the claim, under the browser's tap slop
  const mid = m.drawn();
  f.up(16);
  const drift = { mid, ...m.drawn(), isOpen: p.more.isOpen, navigated: p.navigated.slice() };
  p.finger(m.tile, 100, 420).up(80);
  const tap = { isOpen: p.more.isOpen, navigated: p.navigated.slice() };

  // after a drag the browser made no click of (it went past the slop): the next tap's click, and a keyboard's
  const after = click => {
    const q = page();
    const n = more(q);
    drag(q, n.tile, 420, 470, { steps: 10, ms: 33 });   // springs back
    const sprang = n.drawn();
    click(q, n.tile);
    return { sprang, isOpen: q.more.isOpen, navigated: q.navigated.slice() };
  };
  out.tap = { go, drift, tap,
              tapAfter: after((q, el) => q.finger(el, 100, 420).up(80)),
              keyboard: after((q, el) => el.dispatchEvent(new Ev('click', { bubbles: true, cancelable: true, detail: 0 }))) };
}

// -- a pen's drag: its click lands on the sheet that held it
{
  const p = page();
  const npEl = p.document.getElementById('npSheet');
  p.np.init();
  p.np.show();
  npEl._scrollMax = 650;
  p.document.querySelector('.np-screen')._rect = { height: 1450 };
  let hides = 0;
  const hide = p.np.hide;
  p.np.hide = function () { hides++; return hide.call(this); };
  const cover = p.document.querySelector('.np-cover-wrap');
  drag(p, cover, 200, 260, { steps: 10, type: 'pen' });
  const back = { ...drawn(npEl), isOpen: p.np.isOpen, hides };
  drag(p, cover, 200, 420, { steps: 22, hold: 150, type: 'pen' });
  out.pen = { back, leave: { ...drawn(npEl), isOpen: p.np.isOpen, hides } };
}

// -- the tablet: Now Playing's card scrolls and leaves, its scrim takes no drag
{
  const p = page({ width: 950, height: 700, panNone: input.panNoneTablet });
  const npEl = p.document.getElementById('npSheet');
  const card = p.document.querySelector('.np-screen');
  p.np.init();
  p.np.show();
  card._scrollMax = 700;                                // the card is the scroller, the sheet its scrim
  card._rect = { y: 40, height: 620 };                  // a quarter: 155
  p.document.animations = (el, opts) => (opts.subtree && el === npEl && npEl.classList.contains('is-settling')
    ? [{ transitionProperty: 'transform', effect: { target: card } }] : []);
  const cover = p.document.querySelector('.np-cover-wrap');
  card.scrollTop = 300;
  const scrolled = drag(p, cover, 200, 400, { steps: 20 });
  const scrolledOut = { panned: scrolled.panning, scrollTop: card.scrollTop, ...drawn(npEl), isOpen: p.np.isOpen };
  const scrim = drag(p, npEl, 100, 500, { steps: 20 });
  const scrimOut = { panned: scrim.panning, ...drawn(npEl), isOpen: p.np.isOpen };
  card.scrollTop = 0;
  drag(p, cover, 200, 400, { steps: 20, hold: 150 });
  const released = { ...drawn(npEl), isOpen: p.np.isOpen };
  npEl.dispatchEvent(new Ev('transitionend', { bubbles: true, propertyName: 'transform' }));   // the scrim's: not it
  const scrimEnd = { isOpen: p.np.isOpen };
  card.dispatchEvent(new Ev('transitionend', { bubbles: true, propertyName: 'transform' }));
  out.tablet = { scrolled: scrolledOut, scrim: scrimOut, released, scrimEnd, ended: { ...drawn(npEl), isOpen: p.np.isOpen } };
}

out.away.then(seen => console.log(JSON.stringify({ ...out, away: seen })));
"""


def _run() -> dict:
    code = "\n".join([
        _between(SHELL, "  const SHEET_CLAIM", "\n  // The transport button spins"),
        _function("updateNavActive"),
        "  const FAB_HIDDEN_ROUTES = new Set(['friends']);",
        _function("updateFabVisibility"),
        _function("transportBusy"),
        _function("mountWindowBody"),
        _function("removeWindow"),
        _function("mountRoute"),
        _object("sheet"),
        _object("moreDrawer"),
    ])
    markup = _between(INDEX, '  <div id="npSheet"', "  <!-- Queue sheet")
    listener = _between(SHELL, "document.addEventListener('np-update', e => {\n      const d = e.detail || {};", "\n    });")
    listener = f"let _lastNpMediaFileId, _lastNpPreviewTrackId, _lastNpTrackId; ({listener.split(', ', 1)[1]}\n    }})"
    payload = json.dumps({"code": code, "npMarkup": markup, "listener": listener, "panNone": _no_pan(), "panNoneTablet": _no_pan(TABLET)})
    result = subprocess.run([NODE, "-e", DRIVER, str(REPO_ROOT / "tests" / "dom_page.js")],
                            input=payload, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.fixture(scope="module")
def run():
    if NODE is None:
        pytest.skip("node not installed")
    return _run()


REST = {"classes": "drawer", "offset": ""}


def test_the_more_drawer_opens_and_closes_by_each_of_its_ways(run):
    """The scrim, the handle and the close button each close what the More tab
    opened: the tab lit and the assistant's button away while it is open, the
    route's own state back after. A row closes it and goes to its section."""
    for way in ("scrim", "handle", "close"):
        assert run["ways"][way] == {"opened": {"overlay": True, "isOpen": True, "tab": "page", "fab": False},
                                    "closed": {"overlay": False, "isOpen": False, "tab": None, "fab": True}}, way
    assert run["ways"]["row"] == {"overlay": False, "navigated": ["more/network"]}
    assert run["ways"]["toggle"] == [True, False]


def test_a_drag_leaves_past_a_quarter_or_at_a_fling_and_springs_back_otherwise(run):
    """A quarter of the sheet's visible height (100 of a 400 drawer) or a
    downward fling of 0.5 px/ms over the last 100 ms: a flick leaves at any
    distance, a finger rested before it lifts is no fling, and a drag past
    the quarter flung back up at the end stays. Either way the drag's offset
    and classes are gone once it settles (no transition here: the page's
    stylesheet runs none, as with reduced motion)."""
    t = run["thresholds"]
    assert t["slow to 96, rested"] == {"open": True, "dismissed": False, **REST}
    assert t["slow to 104, rested"] == {"open": False, "dismissed": True, **REST}
    assert t["a flick of 40"]["dismissed"] is True          # 40 px in three frames, lifted at the next
    assert t["a flick of 40, rested"]["dismissed"] is False  # the same, lifted 200 ms after
    assert t["a slow 40"]["dismissed"] is False             # the same 40 px over 400 ms
    assert t["to 160, then flung back up"] == {"open": True, "dismissed": False, **REST}
    assert t["on the header to 104"]["dismissed"] is True


def test_scrolling_wins_in_a_list_scrolled_off_its_top_and_the_header_does_not_wait(run):
    """A drag down that lands in the drawer's list scrolled 40 px down is the
    list's: the browser pans it to its top and the drawer never moves. The
    same drag from the title row is the drawer's, the list as it was."""
    assert run["scrolled"] == {"panned": True, "scrollTop": 0, "open": True, "isOpen": True, **REST}
    assert run["scrolledHeader"] == {"scrollTop": 40, "isOpen": False}


def test_the_content_takes_only_a_drag_that_starts_down(run):
    """At the list's top a drag that starts up scrolls the list, one that
    starts sideways is nobody's; the header takes a drag up too (it has no
    pan of the browser's) and never moves the sheet above its rest."""
    assert run["contentUp"] == {"panned": True, "scrollTop": 100, "open": True, "isOpen": True, **REST}
    assert run["contentSideways"]["isOpen"] is True and run["contentSideways"]["classes"] == "drawer"
    assert run["headerUp"]["prevented"] == [False, True, True, True, True, True, True, True]
    assert run["headerUp"]["isOpen"] is True and run["headerUp"]["classes"] == "drawer"


def test_the_browser_is_refused_only_the_moves_the_sheet_took(run):
    """Under the 6 px claim the touchmoves are the browser's (a tap's wobble
    stays a tap); from the move that crosses it the sheet takes the drag and
    refuses the browser every move — no pan, no pull to refresh — and the
    sheet follows the finger."""
    assert run["claim"]["prevented"] == [False, False, True, True, True]
    assert run["claim"]["panned"] is False
    assert run["claim"]["mid"] == {"open": True, "classes": "drawer is-dragged", "offset": "50px"}


def test_a_mouse_drags_nothing_and_a_cancelled_drag_springs_back(run):
    assert run["mouse"] == {"open": True, "isOpen": True, **REST}
    assert run["cancelled"]["mid"] == {"open": True, "classes": "drawer is-dragged", "offset": "160px"}
    assert run["cancelled"]["after"] == {"open": True, **REST} and run["cancelled"]["isOpen"] is True


def test_now_playing_leaves_by_its_hide_and_its_seek_bar_keeps_its_drag(run):
    """Now Playing at its top leaves by `hide` (the chevron's), the
    assistant's button back. A drag that lands on the seek bar scrubs and
    never moves the sheet — whether the bar takes the pointer itself (a
    track's length known) or lets it pass (none: `data-own-drag`). Scrolled
    down, the sheet's own scroll wins."""
    np = run["np"]
    assert np["shown"] == {"open": True, "fab": False}
    assert np["scrub"]["isOpen"] is True and np["scrub"]["classes"] == "np-sheet" and len(np["scrub"]["seeks"]) == 1
    assert np["idleBar"] == {"open": True, "classes": "np-sheet", "offset": "", "isOpen": True}
    assert np["scrolled"] == {"panned": True, "scrollTop": 0, "isOpen": True}
    assert np["dismissed"] == {"open": False, "classes": "np-sheet", "offset": "", "isOpen": False, "fab": True}


def test_a_node_that_is_not_heard_leaves_the_player_as_it_last_said(run):
    """B-592: no 0:00 and no Play for a node that does not answer. What a drag
    of the bar drew goes back where the node does not take the seek, at once
    where it is not heard: nothing says when it would."""
    away = run["away"]
    said = ["01:15", "05:00", "25%", "Pause", "on"]
    assert away["said"] == away["away"] == away["dragged"] == away["refused"] == said
    assert away["back"] == away["notTaken"] == ["01:16", "05:00", "25.5%", "Play", "on"]
    assert away["ahead"] == away["taken"] == ["2:30", "05:00", "50%", "Play", "on"]
    assert away["drawn"] == ["1:30", "05:00", "30%", "Play", "on"]
    assert away["bothLost"] == away["taken"]
    assert away["secondLost"] == away["onItsWay"] == ["1:00", "05:00", "20%", "Play", "on"]
    assert away["seeks"] == [150, 150, 150, 60, 90, 60, 90, 240]
    assert away["taps"] == [0, 1]


def test_a_section_opened_from_over_now_playing_is_seen(run):
    """On the phone the player would cover it, on the tablet the section's
    window has the player's own layer: they are never open together."""
    assert run["section"] == {"phone": [True, False, True], "tablet": [True, False, True]}


def test_now_playing_gives_way_to_the_strip():
    """The strip stands above Now Playing on the tablet, its card in the room
    beneath; on the phone the sheet starts where the strip ends (B-592)."""
    rules, tablet = _rules(CSS), _rules(CSS, TABLET)
    assert rules[".np-sheet"]["inset"] == "var(--strip-h) 0 0"
    assert tablet[".np-sheet"]["inset"] == "0" and "var(--strip-h)" in tablet[".np-sheet"]["padding-top"]
    assert int(tablet[".np-sheet"]["z-index"]) < int(tablet[".notice-strip"]["z-index"]) < int(rules[".queue-sheet"]["z-index"])


def test_a_settle_ends_at_its_transitionend(run):
    """Where the stylesheet runs a transition, a release settles through it:
    the drawer stays open, `is-settling`, until the transitionend of its own
    transform (another property's or another box's end is not it); a
    spring-back keeps its classes until then. A touch while it settles is no
    drag. Opened again while it leaves, the open wins and the leaving's end
    closes nothing; closed another way, the cancelled transition leaves it at
    rest."""
    s = run["settle"]
    assert s["back"]["released"] == {"open": True, "classes": "drawer is-dragged is-settling", "offset": "0px"}
    assert s["back"]["others"] == s["back"]["released"]
    assert s["back"]["ended"] == {"open": True, **REST}
    assert s["leave"]["released"] == {"open": True, "classes": "drawer is-dragged is-settling", "offset": "800px",
                                      "isOpen": True}
    assert s["leave"]["grabbed"] == {"open": True, "classes": "drawer is-dragged is-settling", "offset": "800px"}
    assert s["leave"]["ended"] == {"open": False, **REST, "isOpen": False}
    assert s["reopened"] == {"open": True, **REST, "isOpen": True,
                             "after": {"open": True, **REST, "isOpen": True}}
    assert s["closedMeanwhile"] == {"open": False, **REST, "isOpen": False}


def test_a_drag_the_sheet_took_is_no_tap(run):
    """A finger that lands on a tile and drifts 7 px — past the sheet's claim,
    under the browser's tap slop — moved the drawer, so the click the browser
    still makes of it reaches nothing, as a native sheet's pan cancels the
    touches under it: the drawer springs back and stays, the tile goes
    nowhere. The next tap is a tap, and after a drag the browser made no
    click of so are the next tap and a click from the keyboard. A pen's drag, whose click lands on
    the sheet that held it — Now Playing's scrim tap — closes nothing by it:
    it springs back, or leaves once, by the sheet's own close."""
    t = run["tap"]
    assert t["drift"]["mid"] == {"open": True, "classes": "drawer is-dragged", "offset": "7px"}
    assert {k: v for k, v in t["drift"].items() if k != "mid"} == {"open": True, "isOpen": True, "navigated": [],
                                                                   **REST}
    assert t["tap"] == {"isOpen": False, "navigated": [t["go"]]}
    for after in ("tapAfter", "keyboard"):
        assert t[after] == {"sprang": {"open": True, **REST}, "isOpen": False, "navigated": [t["go"]]}, after
    assert run["pen"]["back"] == {"open": True, "classes": "np-sheet", "offset": "", "isOpen": True, "hides": 0}
    assert run["pen"]["leave"] == {"open": False, "classes": "np-sheet", "offset": "", "isOpen": False, "hides": 1}


def test_on_the_tablet_now_playing_moves_its_card_and_its_scrim_takes_no_drag(run):
    """With the tablet's rules the sheet is the card's scrim and gives the
    browser no pan, yet the card it holds still scrolls: a drag in the card
    scrolled down pans it, the pan rule stopping at the nearest scroller as
    Chrome's does. A drag on the scrim moves nothing. At the card's top a
    drag leaves through the card's own transition, the screen's height away;
    the scrim's end is not it."""
    tb = run["tablet"]
    at_rest = {"open": True, "classes": "np-sheet", "offset": "", "isOpen": True}
    assert tb["scrolled"] == {"panned": True, "scrollTop": 100, **at_rest}
    assert tb["scrim"] == {"panned": False, **at_rest}
    assert tb["released"] == {"open": True, "classes": "np-sheet is-dragged is-settling", "offset": "700px",
                              "isOpen": True}
    assert tb["scrimEnd"] == {"isOpen": True}
    assert tb["ended"] == {"open": False, "classes": "np-sheet", "offset": "", "isOpen": False}


def test_the_stylesheet_gives_the_browser_no_pan_where_the_sheet_takes_the_drag():
    """The zones the script names are the stylesheet's touch-action: none,
    and so is the drawer's scrim; on the tablet Now Playing's is pinch-zoom
    (no pan either, a pinch still the card's); every
    scroller of the two sheets and the pickers' list contain their overscroll,
    and the page beneath an open sheet does not overscroll at all — no pull to
    refresh. The finger moves the sheet by --sheet-drag alone (a transform: no
    layout), mapped onto the card on the tablet, and onto the card of a sheet
    with a handle over its scrim in both layouts; a settle's duration is
    --sheet-settle, none under reduced motion. The seek bar owns its drag in
    the markup."""
    zones = set(re.findall(r"zone: '([^']+)'", SHELL))
    assert zones == {".np-control-bar", ".drawer-handle, .drawer-title-row",
                     ".sheet-handle, .add-gear-head", ".sheet-handle, .hqp-card-bar"}
    phone = set(_no_pan())
    for zone in zones:
        assert set(s.strip() for s in zone.split(",")) <= phone, zone
    assert {".more-scrim", ".np-progress-track"} <= phone
    assert ".np-sheet" not in phone                          # the phone's sheet is its own scroller
    rules = _rules(CSS)
    tablet = _rules(CSS, TABLET)
    assert tablet[".np-sheet"]["touch-action"] == "pinch-zoom"  # the tablet's is the card's scrim, a pinch still its

    assert rules[".np-sheet"]["overscroll-behavior-y"] == "contain"
    assert tablet[".np-sheet > .np-screen"]["overscroll-behavior-y"] == "contain"
    assert rules[".more-list"]["overscroll-behavior"] == "contain"
    assert rules[".add-gear-results"]["overscroll-behavior"] == "contain"
    assert (":root:has(.np-sheet:not([hidden]), .more-overlay:not([hidden]), .add-gear-overlay:not([hidden]), "
            ".hqp-card-overlay) {\n  overscroll-behavior-y: contain;\n}") in CSS

    assert rules[".np-sheet.is-dragged"] == {"transform": "translateY(var(--sheet-drag))"}
    assert rules[".more-overlay .drawer.is-dragged"] == {"transform": "translateY(var(--sheet-drag))"}
    assert tablet[".np-sheet.is-dragged"] == {"transform": "none"}
    assert tablet[".np-sheet.is-dragged > .np-screen"] == {"transform": "translateY(var(--sheet-drag))"}
    assert tablet[".more-overlay .drawer.is-dragged"] == {
        "transform": "translate(-50%, calc(-50% + var(--sheet-drag)))"}
    cards = (".add-gear-overlay", ".add-gear-sheet"), (".hqp-card-overlay", ".hqp-card")
    settle = "transform var(--sheet-settle) var(--ease-standard)"
    assert rules[".np-sheet.is-settling"] == rules[".more-overlay .drawer.is-settling"] == {"transition": settle}
    assert tablet[".np-sheet.is-settling > .np-screen"] == {"transition": settle}
    for scrim, card in cards:          # the card moves, never its scrim; the same in both layouts
        assert rules[f"{scrim}.is-dragged > {card}"] == {"transform": "translateY(var(--sheet-drag))"}
        assert rules[f"{scrim}.is-settling > {card}"] == {"transition": settle}
        assert f"{scrim}.is-dragged > {card}" not in tablet and "transform" not in tablet[card]
    reduced = _rules(CSS, "(prefers-reduced-motion: reduce)")
    for box in (".np-sheet", ".add-gear-overlay", ".hqp-card-overlay"):
        assert rules[box]["--sheet-settle"] == "var(--dur-base)"
        assert reduced[box] == {"--sheet-settle": "0s"}
    # the script moves the sheet by the property alone and never by a length of its own
    drag = _between(SHELL, "  function sheetDrag(", "\n  // The transport button spins")
    assert re.findall(r"\.style\.(\w+)", drag) == ["setProperty", "removeProperty"]

    assert '<div class="np-progress-track" id="npProgressTrack" data-own-drag>' in INDEX


# -- The sheets that draw a handle (B-450) ---------------------------------

FAMILY_DRIVER = r"""
'use strict';
const vm = require('node:vm');
const { Window, Ev, finger } = require(process.argv[process.argv.length - 1]);
const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const flush = () => new Promise(r => setImmediate(r));
let beginAnew = 'code';                // where an account with no key is begun anew (the status's word)
const anewAsked = [];

// A page that runs the openers as written; `answers` is the node: a path and
// what it answers to a request (or a promise of it)
function page({ width = 360, height = 800, panNone = input.panNone, answers = {} } = {}) {
  const win = new Window({ innerWidth: width, innerHeight: height });
  const document = win.document;
  const asked = [], toasts = [], aborted = [], words = {};
  const ctx = {
    window: win, document, console, setTimeout: () => 0,
    escapeHtml: s => String(s).replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`),
    escapeProfileHtml: s => String(s).replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`),
    PROFILE_ICONS: { close: 'x' }, SETTINGS_ICONS: { check: 'v', rightCh: '>' },
    ADDABLE_CATEGORIES: [{ id: 'headphones', label: 'Headphones' }, { id: 'dac', label: 'DAC' }],
    ALBUMS_SORT_CHECK_SVG: '<svg></svg>', variantLabel: v => v.label,
    mdToHtml: s => `<p>${s}</p>`, fmtDayHm: () => 'Dec 14, 10:00', hqpPhrase: s => String(s),
    openCompareByEar() {}, stepUpHostNote: () => '',
    parseHash: () => 'home', render() {},
    notices: { toast: t => toasts.push(t.title), ownChange: () => 'own' },
    libraryWake: { on: () => ({ abort: () => aborted.push('library') }),
                   onEvent: (name, fn) => { words[name] = fn; return { abort() {} }; } },
    openModal: html => {
      const d = document.createElement('dialog');
      d.innerHTML = html;
      document.body.appendChild(d);
      return { el: d, close() {} };
    },
    fetch: async (url, opts = {}) => {
      asked.push({ url, method: opts.method || 'GET', body: opts.body ? JSON.parse(opts.body) : null });
      return answers[url] ? answers[url](opts) : { ok: false, json: async () => ({}) };
    },
  };
  win.confirmDestructive = async () => false;
  win.Sautium = { auth: {
    status: async () => ({ password_login: true, begin_anew: beginAnew }),
    words: () => ({ anew: { ask: 'Password lost?', can: 'Start over.', in_window: 'In its window.' } }),
    showLoginGate: asked => anewAsked.push(asked),
    passwordField: (v, id, ac, attr) => `<div class="pw-field"><input class="add-gear-input" type="password" ${attr}></div>`,
    NEW_IDENTITY_COSTS: 'A new identity starts with no friends.',
  } };
  vm.createContext(ctx);
  vm.runInContext(input.code + `
    this.__ = { openFriendActions, openSettingsPicker, addGearSheet, openHqpCard, openBackupSheet,
                openTermsSheet, askAboutTheKey, openAlbumsSortPicker, openVariantPicker };`, ctx);
  return { win, document, asked, toasts, aborted, words, ...ctx.__,
           finger: (el, x, y, o = {}) => finger(win, el, x, y, { panNone, ...o }) };
}

// A slow finger from y0 down to y1, rested before it lifts: a drag by its distance alone
function drag(p, el, y0, y1, { steps = 12, ms = 16, hold = 200, x = 100, type = 'touch' } = {}) {
  const f = p.finger(el, x, y0, { type });
  for (let i = 1; i <= steps; i++) f.move(x, y0 + (y1 - y0) * i / steps, ms);
  f.up(hold);
  return f;
}
// What a sheet shows: in the page or not, its classes, the finger's offset
const at = o => ({ shown: !!o.parentNode && !o.hidden, classes: o.className, offset: o.style.getPropertyValue('--sheet-drag') });
const sized = (o, card = '.add-gear-sheet') => { o.querySelector(card)._rect = { y: 400, height: 400 }; };  // a quarter: 100
const posts = p => p.asked.filter(a => a.method !== 'GET');
const TERMS = { version: 1, sha256: 'ab12', title: 'Data terms', body: 'Records computed from music.', accepted: [],
                ask: true };
const termsPage = (post, terms = TERMS) => page({ answers: {
  '/api/settings/terms': opts => (opts.method === 'POST' ? post(opts) : { ok: true, json: async () => terms }),
} });
const refused = () => ({ ok: false, json: async () => ({ detail: 'The node holds another version now.' }) });

(async () => {
  const out = {};

  // -- a form: its field keeps its drag; the head's drag closes it, nothing saved
  {
    const p = page();
    const friend = { id: 7, display_name: 'Ada', username: 'ada', invite_code: 'X1', source: 'friend' };
    p.openFriendActions(friend, () => {});
    const o = p.document.querySelector('.add-gear-overlay');
    sized(o);
    const field = drag(p, o.querySelector('#frName'), 470, 640);
    const onField = { panned: field.panning, ...at(o) };
    drag(p, o.querySelector('.add-gear-title'), 410, 560);
    p.openFriendActions(friend, () => {});
    out.form = { onField, dragged: at(o), posts: posts(p),
                 reopened: p.document.querySelector('#frName').getAttribute('value') };
  }

  // -- the Add gear sheet, made once and hidden: its own close
  {
    const p = page();
    p.addGearSheet.open();
    const o = p.addGearSheet.el;
    sized(o);
    drag(p, o.querySelector('.add-gear-title'), 410, 560);
    out.addGear = { ...at(o), isOpen: p.addGearSheet.isOpen };
    p.addGearSheet.open();
    out.addGear.again = { ...at(o), isOpen: p.addGearSheet.isOpen };
  }

  // -- a picker: its list scrolled to its choice scrolls; the head's drag is no pick
  {
    const p = page();
    const options = Array.from({ length: 12 }, (_, i) => ({ id: 'm' + i, label: 'Modulator ' + i }));
    const picked = [];
    p.openSettingsPicker({ title: 'Modulator', options, currentId: null }).then(id => picked.push(id));
    const o = p.document.querySelector('.add-gear-overlay');
    sized(o);
    const list = o.querySelector('.add-gear-results');
    list._scrollMax = 300;
    list.scrollTop = 120;
    const f = drag(p, o.querySelector('[data-pick="m5"]'), 420, 600);
    await flush();
    const scrolled = { panned: f.panning, scrollTop: list.scrollTop, ...at(o), picked: picked.slice() };
    const pen = { steps: 6, type: 'pen' };
    drag(p, o.querySelector('[data-pick="m5"]'), 420, 470, pen);     // its click lands on the overlay: the scrim
    await flush();
    const penBack = { ...at(o), picked: picked.slice() };
    drag(p, o.querySelector('.add-gear-title'), 410, 560);
    await flush();
    out.picker = { scrolled, penBack, ...at(o), picked };
  }

  // -- a name's card: its body scrolled scrolls; its bar's drag closes it
  {
    const p = page({ answers: { '/api/hqplayer/facts?kind=filter&name=poly-sinc-gauss-long': () => ({
      ok: true, json: async () => ({ title: 'poly-sinc-gauss-long', status: [['A long Gaussian filter.']], sections: [], link: null }),
    }) } });
    await p.openHqpCard('filter', 'poly-sinc-gauss-long');
    const o = p.document.querySelector('.hqp-card-overlay');
    sized(o, '.hqp-card');
    const body = o.querySelector('.hqp-card-body');
    body._scrollMax = 200;
    body.scrollTop = 50;
    const f = drag(p, o.querySelector('.hqp-card-status'), 470, 640);
    const scrolled = { panned: f.panning, scrollTop: body.scrollTop, ...at(o) };
    drag(p, o.querySelector('.hqp-card-title'), 410, 560);
    out.card = { scrolled, ...at(o) };
  }

  // -- Backup: its close stops listening to the node's words
  {
    const p = page();
    p.openBackupSheet();
    const o = p.document.querySelector('[data-backup-sheet]');
    sized(o);
    drag(p, o.querySelector('.sheet-handle'), 408, 560);
    await flush();
    out.backup = { ...at(o), aborted: p.aborted };
  }

  // -- the terms while they ask: Not now's button, and a drag
  {
    const p = termsPage(() => ({ ok: true, json: async () => ({}) }));
    await p.openTermsSheet();
    const o = p.document.querySelector('[data-terms-sheet]');
    const handle = !!o.querySelector('.sheet-handle');
    o.querySelector('[data-answer="not_now"]').click();
    await flush();
    out.termsButton = { handle, ...at(o), posts: posts(p), toasts: p.toasts };
  }
  {
    let answer = null;
    const p = termsPage(() => new Promise(r => { answer = r; }));
    await p.openTermsSheet();
    const o = p.document.querySelector('[data-terms-sheet]');
    sized(o);
    const handle = !!o.querySelector('.sheet-handle');
    drag(p, o.querySelector('.add-gear-title'), 410, 560);
    await flush();
    const waiting = { ...at(o), disabled: o.querySelector('[data-answer="accept"]').disabled };
    if (answer) answer({ ok: true, json: async () => ({}) });
    await flush();
    out.termsDrag = { handle, waiting, ...at(o), posts: posts(p), toasts: p.toasts };
  }
  {
    let answer = null;
    const p = termsPage(() => new Promise(r => { answer = r; }));
    await p.openTermsSheet();
    const o = p.document.querySelector('[data-terms-sheet]');
    sized(o);
    o.querySelector('[data-answer="accept"]').click();
    await flush();
    drag(p, o.querySelector('.add-gear-title'), 410, 560);
    await flush();
    const waiting = at(o);
    if (answer) answer({ ok: true, json: async () => ({}) });
    await flush();
    out.termsAccepting = { waiting, ...at(o), posts: posts(p).map(a => a.body.answer), toasts: p.toasts };
  }
  {
    const p = termsPage(refused);
    await p.openTermsSheet();
    const o = p.document.querySelector('[data-terms-sheet]');
    o.querySelector('[data-answer="not_now"]').click();
    await flush();
    const q = termsPage(refused);
    await q.openTermsSheet();
    const n = q.document.querySelector('[data-terms-sheet]');
    sized(n);
    drag(q, n.querySelector('.add-gear-title'), 410, 560);
    await flush();
    const said = s => ({ msg: s.querySelector('[data-msg]').textContent, disabled: s.querySelector('[data-answer="not_now"]').disabled });
    out.termsRefused = { button: { ...at(o), ...said(o), posts: posts(p) }, drag: { ...at(n), ...said(n), posts: posts(q) } };
  }
  // -- Accept in flight: the pressed button spins, both are latched, a click
  //    meanwhile sends nothing; the node's answer takes the sheet — or, refused,
  //    frees the buttons with its words
  {
    let answer = null;
    const p = termsPage(() => new Promise(r => { answer = r; }));
    await p.openTermsSheet();
    const o = p.document.querySelector('[data-terms-sheet]');
    const accept = o.querySelector('[data-answer="accept"]'), notNow = o.querySelector('[data-answer="not_now"]');
    const look = () => ({ accept: { disabled: accept.disabled, spins: accept.classList.contains('is-loading') },
                          notNow: { disabled: notNow.disabled, spins: notNow.classList.contains('is-loading') } });
    accept.click();
    await flush();
    const waiting = look();
    // a browser sends a disabled button no click; one sent all the same (a key's
    // path, a page that missed the latch) meets the sheet's own latch
    for (const b of [accept, notNow]) b.click();
    await flush();
    const clicked = posts(p).length;
    answer({ ok: false, json: async () => ({ detail: 'The node holds another version now.' }) });
    await flush();
    const refusedAt = { ...look(), shown: at(o).shown, msg: o.querySelector('[data-msg]').textContent };
    accept.click();
    await flush();
    answer({ ok: true, json: async () => ({}) });
    await flush();
    out.termsPending = { waiting, clicked, refused: refusedAt, ...at(o), posts: posts(p).map(a => a.body.answer),
                         toasts: p.toasts };
  }
  // -- the node's ask, answered before the sheet read its text (a connect's
  //    word computed before an answer that commits as it is sent): the text
  //    read says nothing is asked, and no sheet opens; Network's row still
  //    opens it to read
  {
    const answered = { ...TERMS, ask: false, accepted: [{ version: 1, at: '2026-12-14T10:00:00Z' }] };
    const p = termsPage(refused, answered);
    await p.openTermsSheet();
    const asked = !!p.document.querySelector('[data-terms-sheet]');
    await p.openTermsSheet({ fromRow: true });
    const row = p.document.querySelector('[data-terms-sheet]');
    const q = termsPage(refused, { ...TERMS, ask: false, not_now: 1 });
    await q.openTermsSheet();
    // the read made before another page's answer, its word arriving while the
    // read is on its way back: the newer word wins, and nothing is left asking
    const crossing = async word => {
      let read = null;
      const c = page({ answers: { '/api/settings/terms': () => new Promise(r => { read = r; }) } });
      c.words.terms({ ...TERMS });
      await flush();
      if (word) c.words.terms({ version: 1, accepted: [{ version: 1, at: '2026-12-14T10:00:00Z' }], ask: false });
      read({ ok: true, json: async () => TERMS });
      await flush();
      return !!c.document.querySelector('[data-terms-sheet]');
    };
    out.termsStale = { asked, row: !!row && !row.hasAttribute('data-asking'),
                       putOff: !!q.document.querySelector('[data-terms-sheet]'),
                       overtaken: await crossing(true), notOvertaken: await crossing(false) };
  }
  // -- what the asking sheet says he has now: nothing, or the version before
  {
    const lead = async terms => {
      const p = termsPage(refused, { ...TERMS, ...terms });
      await p.openTermsSheet();
      return p.document.querySelector('.terms-lead').textContent.replace(/\s+/g, ' ');
    };
    out.termsLead = [await lead({}), await lead({ version: 2, accepted: [{ version: 1, at: '2026-12-14T10:00:00Z' }] })];
  }
  // -- the terms opened from Network once accepted: a drag closes them
  {
    const p = termsPage(refused, { ...TERMS, ask: false, accepted: [{ version: 1, at: '2026-12-14T10:00:00Z' }] });
    await p.openTermsSheet({ fromRow: true });
    const o = p.document.querySelector('[data-terms-sheet]');
    sized(o);
    drag(p, o.querySelector('.add-gear-title'), 410, 560);
    await flush();
    out.termsAccepted = { ...at(o), posts: posts(p) };
  }

  // -- the identity sheet: no scrim; its field keeps its drag, its scrolled body
  //    scrolls first, and a drag is its ×: the node's next word asks again
  {
    const p = page();
    await p.askAboutTheKey('another_identity');
    const o = p.document.querySelector('.add-gear-overlay');
    sized(o);
    const body = o.querySelector('.add-gear-row');
    body._scrollMax = 200;
    o.click();
    const scrim = at(o);
    const onField = drag(p, o.querySelector('[data-key-pass]'), 470, 640);
    const field = { panned: onField.panning, ...at(o) };
    body.scrollTop = 60;
    const f = drag(p, body.querySelector('p'), 450, 620);
    const scrolled = { panned: f.panning, scrollTop: body.scrollTop, ...at(o) };
    drag(p, body.querySelector('p'), 450, 620);
    const dragged = at(o);
    await p.askAboutTheKey('interrupted');
    const next = p.document.querySelector('.add-gear-overlay');
    const asked = { again: next !== o, title: next.querySelector('.add-gear-title').textContent };
    next.querySelector('[data-cancel]').click();
    await p.askAboutTheKey('interrupted');
    const third = p.document.querySelector('.add-gear-overlay');
    const lost = overlay => ({ says: (overlay.querySelector('[data-lost]') || { textContent: null }).textContent,
                               door: !!overlay.querySelector('[data-anew]') });
    const wayOut = { interrupted: lost(third), another: lost(o) };
    third.querySelector('[data-anew]').click();
    wayOut.pressed = { asked: anewAsked.slice(), sheets: p.document.querySelectorAll('.add-gear-overlay').length };
    for (const at of ['window', null]) {
      beginAnew = at;
      await p.askAboutTheKey('interrupted');
      const sheet = p.document.querySelector('.add-gear-overlay');
      wayOut[at || 'keyLost'] = lost(sheet);
      sheet.querySelector('[data-cancel]').click();
    }
    beginAnew = 'code';
    out.wayOut = wayOut;
    out.identity = { handle: !!o.querySelector('.sheet-handle'), scrim, field, scrolled, dragged, asked,
                     byX: { closed: !next.parentNode, again: !!third && third !== next } };
  }

  // -- Sort albums by and Pick variant: centred cards with no handle
  {
    const p = page();
    p.openAlbumsSortPicker('release_year', () => {});
    p.openVariantPicker([{ variant_id: 1, label: '96 kHz · 24-bit' }, { variant_id: 2, label: '44.1 kHz · 16-bit' }],
                        1, false, () => {});
    out.centred = p.document.querySelectorAll('dialog > .confirm-sheet').map(c => ({
      title: c.querySelector('.sheet-title').textContent,
      handle: !!c.querySelector('.sheet-handle'),
      rows: c.querySelectorAll('.sort-row').length,
    }));
  }

  // -- the tablet: the card drags by its head, through the card's own transition
  {
    const p = page({ width: 818, height: 1180, panNone: input.panNoneTablet });
    p.addGearSheet.open();
    const o = p.addGearSheet.el;
    const card = o.querySelector('.add-gear-sheet');
    card._rect = { y: 300, height: 560 };     // a quarter: 140
    p.document.animations = (el, opts) => (opts.subtree && el === o && o.classList.contains('is-settling')
      ? [{ transitionProperty: 'transform', effect: { target: card } }] : []);
    drag(p, o.querySelector('.add-gear-title'), 330, 520);
    const released = { ...at(o), isOpen: p.addGearSheet.isOpen };
    o.dispatchEvent(new Ev('transitionend', { bubbles: true, propertyName: 'transform' }));    // the scrim's: not it
    const scrimEnd = { isOpen: p.addGearSheet.isOpen };
    card.dispatchEvent(new Ev('transitionend', { bubbles: true, propertyName: 'transform' }));
    out.tablet = { released, scrimEnd, ended: { ...at(o), isOpen: p.addGearSheet.isOpen } };
  }

  console.log(JSON.stringify(out));
})().catch(e => { console.error(e && e.stack || e); process.exit(1); });
"""


def _run_family() -> dict:
    code = "\n".join([
        _between(SHELL, "  const SHEET_CLAIM", "\n  // The transport button spins"),
        _function("onceInFlight"),
        _between(SHELL, "  const _freshSeq = new Map();", "\n  /* ---- The output's words"),
        _function("openFriendActions"),
        _function("openSettingsPicker"),
        _object("addGearSheet"),
        _function("openHqpCard"),
        _function("openBackupSheet"),
        _between(SHELL, "  function termsAcceptedOn(", "\n  /* Network's Terms group"),
        _between(SHELL, "  let keySheetOpen = false;", "\n  // The key's making in words"),
        _between(SHELL, "  const ALBUMS_SORTS = [", "\n  const ALBUMS_SORT_CHECK_SVG"),
        _function("openAlbumsSortPicker"),
        _function("openVariantPicker"),
    ])
    payload = json.dumps({"code": code, "panNone": _no_pan(), "panNoneTablet": _no_pan(TABLET)})
    result = subprocess.run([NODE, "-e", FAMILY_DRIVER, str(REPO_ROOT / "tests" / "dom_page.js")],
                            input=payload, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.fixture(scope="module")
def family():
    if NODE is None:
        pytest.skip("node not installed")
    return _run_family()


GONE = {"shown": False, "offset": ""}


def test_a_drag_down_closes_a_form_and_its_field_keeps_its_drag(family):
    """The friend's sheet, a form (his answer 1): a drag that lands in its
    field is the field's — the browser's, the sheet never moves — and the same
    drag from its head closes it as the scrim and × do: nothing is saved, and
    the sheet opened again holds the friend's name, not what was typed."""
    f = family["form"]
    assert f["onField"] == {"panned": True, "shown": True, "classes": "add-gear-overlay", "offset": ""}
    assert f["dragged"] == {**GONE, "classes": "add-gear-overlay"}
    assert f["posts"] == [] and f["reopened"] == "Ada"


def test_the_add_gear_sheet_and_backup_leave_by_their_own_close(family):
    """Add gear, made once and hidden between opens, hides by its own close
    and opens again at rest; Backup's close stops listening to the node's
    words, which a drag's leaving does too."""
    assert family["addGear"] == {**GONE, "classes": "add-gear-overlay", "isOpen": False,
                                 "again": {"shown": True, "classes": "add-gear-overlay", "offset": "", "isOpen": True}}
    assert family["backup"] == {**GONE, "classes": "add-gear-overlay", "aborted": ["library"]}


def test_a_picker_leaves_by_no_pick_and_its_scrolled_list_scrolls_first(family):
    """A setting's picker opened down its list: a drag down on a row scrolls
    the list to its top and picks nothing; a pen's short drag on a row springs
    back, and the click it ends in — on the overlay that held it, which is the
    scrim — neither picks nor closes; the head's drag closes it as its × does,
    answering no pick."""
    pk = family["picker"]
    assert pk["scrolled"] == {"panned": True, "scrollTop": 0, "shown": True, "classes": "add-gear-overlay",
                              "offset": "", "picked": []}
    # a pen's drag that springs back: its click lands on the overlay holding it, the scrim, and closes nothing
    assert pk["penBack"] == {"shown": True, "classes": "add-gear-overlay", "offset": "", "picked": []}
    assert {k: pk[k] for k in ("shown", "offset", "picked")} == {**GONE, "picked": [None]}


def test_a_names_card_leaves_by_its_close_and_its_scrolled_body_scrolls_first(family):
    """HQPlayer's card of a filter's (or a modulator's) name: its body scrolled down scrolls, its
    bar's drag closes the card."""
    c = family["card"]
    assert c["scrolled"] == {"panned": True, "scrollTop": 0, "shown": True, "classes": "hqp-card-overlay", "offset": ""}
    assert {k: c[k] for k in ("shown", "offset")} == GONE


def test_while_the_terms_ask_a_drag_down_is_not_now(family):
    """His answer 3: while the terms ask, a drag down is Not now — the
    button's own answer through the same code, the same request and the same
    end — and the handle stays. The sheet stays away while the node takes the
    answer, its buttons latched as the button's tap latches them."""
    button, dragged = family["termsButton"], family["termsDrag"]
    not_now = [{"url": "/api/settings/terms", "method": "POST",
                "body": {"answer": "not_now", "version": 1, "sha256": "ab12", "act": ""}}]
    assert button["posts"] == dragged["posts"] == not_now
    assert button["handle"] is dragged["handle"] is True
    assert {k: button[k] for k in ("shown", "toasts")} == {k: dragged[k] for k in ("shown", "toasts")} == {
        "shown": False, "toasts": []}
    assert dragged["waiting"] == {"shown": True, "classes": "add-gear-overlay terms-overlay is-dragged is-settling",
                                  "offset": "800px", "disabled": True}


def test_a_drag_while_accept_is_in_flight_waits_for_that_answer(family):
    """A drag while the node takes Accept gives no second answer: the sheet
    stays away until Accept's answer comes, then is gone with its toast."""
    a = family["termsAccepting"]
    assert a["waiting"] == {"shown": True, "classes": "add-gear-overlay terms-overlay is-dragged is-settling",
                            "offset": "800px"}
    assert {k: a[k] for k in ("shown", "posts", "toasts")} == {"shown": False, "posts": ["accept"],
                                                               "toasts": ["Terms accepted"]}


def test_an_answer_in_flight_shows_on_the_button_that_gave_it(family):
    """TERMS-CLICK-1 (the owner's first-run smoke of 0.3.16, 2026-12-21: the
    first click on Accept "did not close" the sheet). The sheet closed on its
    own request's answer all along; what the person saw was an answer in
    flight drawn as no answer — the buttons latched and nothing on them said
    so. Accept pressed: it spins, both buttons are latched, a click meanwhile
    sends nothing; refused, the buttons are free again with the node's words;
    accepted, the sheet is gone with its toast — one request each time."""
    t = family["termsPending"]
    assert t["waiting"] == {"accept": {"disabled": True, "spins": True},
                            "notNow": {"disabled": True, "spins": False}}
    assert t["clicked"] == 1
    assert t["refused"] == {"accept": {"disabled": False, "spins": False},
                            "notNow": {"disabled": False, "spins": False},
                            "shown": True, "msg": "The node holds another version now."}
    assert {k: t[k] for k in ("shown", "posts", "toasts")} == {"shown": False, "posts": ["accept", "accept"],
                                                               "toasts": ["Terms accepted"]}


def test_a_latched_profile_button_looks_latched():
    """A disabled profile button — the latch every sheet's answer sets while
    the node takes it (onceInFlight's caller) — takes the house's disabled
    look: the primary the disabled chip's, as `.btn-primary:disabled`, the
    others faded, as `.btn-secondary:disabled`; and the press dip skips it.
    Until TERMS-CLICK-1 it looked exactly as a live one, so a slow answer
    read as a click that did not take. Its spinner (`.is-loading`) is the
    transport's, small at the button's end, so the word stays where it was."""
    rules = _rules(CSS)
    chip = rules[".btn-primary:disabled"]
    assert rules[".profile-btn:disabled"] == {"cursor": "default"}
    assert rules[".profile-btn.primary:disabled"] == {k: chip[k] for k in ("background", "color")} | {
        "border-color": "var(--color-divider)"}
    assert rules[".profile-btn:not(.primary):disabled"] == {"opacity": "0.5"}
    spin = rules[".profile-btn.is-loading::after"]
    assert spin["inset"] == "auto" and spin["width"] == spin["height"]


def test_the_nodes_ask_opens_the_terms_only_while_they_ask(family):
    """The `terms` word a connection opens with is computed as it connects:
    an answer that commits meanwhile is told after it (the stream is
    registered first, so its `terms` word follows), and the ask it carried
    is stale by the time the sheet reads its text. An ask opens the sheet
    only while the newest of what it heard still asks: a read that finds the
    text answered — accepted, or put off — opens nothing (it opened the
    accepted sheet over a page that had just accepted), and neither does a
    read the answer's word overtook on its way back (it left an asking sheet
    no word would take away). Network's row opens the sheet whatever the
    state, to read it."""
    assert family["termsStale"] == {"asked": False, "row": True, "putOff": False,
                                    "overtaken": False, "notOvertaken": True}


def test_a_not_now_the_node_refuses_brings_the_terms_back_with_its_words(family):
    """A drag's Not now the node refuses ends as the button's: the sheet is
    back where it rests, the node's words under the buttons, the buttons free
    again."""
    r = family["termsRefused"]
    assert r["drag"]["posts"] == r["button"]["posts"] and len(r["drag"]["posts"]) == 1
    rest = {"shown": True, "classes": "add-gear-overlay terms-overlay", "offset": "",
            "msg": "The node holds another version now.", "disabled": False}
    assert {k: r["drag"][k] for k in rest} == {k: r["button"][k] for k in rest} == rest


def test_the_accepted_terms_leave_by_a_drag(family):
    """Opened from Network after Accept, a drag closes the terms and answers
    nothing."""
    assert family["termsAccepted"] == {**GONE, "classes": "add-gear-overlay terms-overlay", "posts": []}


def test_the_terms_say_what_the_node_shares_already(family):
    """A new version asks an owner whose node shares under the one before."""
    none, before = family["termsLead"]
    assert "Accept these terms and this node also shares" in none and "already" not in none
    assert "You accepted version 1, so this node already shares" in before and "Accept version 2" in before
    assert "Accept these terms" not in before


def test_a_password_lost_before_the_account_had_a_key_begins_it_anew(family):
    """Finish your identity asked for the one thing the person did not have,
    and named the removal of the whole node as the way out (B-702). Its door
    is the setup code's form; a launcher's node names its window; a key that
    was made and is lost has neither."""
    door = {"says": "Password lost? Start over.", "door": True}
    assert family["wayOut"] == {
        "interrupted": door, "another": door, "pressed": {"asked": [{"anew": True}], "sheets": 0},
        "window": {"says": "Password lost? Start over. In its window.", "door": False},
        "keyLost": {"says": None, "door": False}}


def test_the_identity_sheets_drag_is_its_x_and_its_scrolled_body_scrolls_first(family):
    """His answer 4: Another identity keeps its handle and no scrim close; its
    password field keeps its drag; its body scrolled down scrolls to its top
    first; at its top a drag closes it as × does — closing decides nothing,
    so the node's next word asks again, as it does after ×."""
    i = family["identity"]
    still = {"shown": True, "classes": "add-gear-overlay", "offset": ""}
    assert i["handle"] is True and i["scrim"] == still
    assert i["field"] == {"panned": True, **still}
    assert i["scrolled"] == {"panned": True, "scrollTop": 0, **still}
    assert i["dragged"] == {**GONE, "classes": "add-gear-overlay"}
    assert i["asked"] == {"again": True, "title": "Finish your identity"}
    assert i["byX"] == {"closed": True, "again": True}


def test_sort_albums_by_and_pick_variant_draw_no_handle(family):
    """His answer 5: the two centred cards keep their rows and lose the
    handle, which promised a drag they do not have."""
    assert family["centred"] == [{"title": "Sort albums by", "handle": False, "rows": 5},
                                 {"title": "Pick variant", "handle": False, "rows": 2}]
    for opener in ("openAlbumsSortPicker", "openVariantPicker"):
        assert "sheet-handle" not in _function(opener) and "Drag(" not in _function(opener)


def test_on_the_tablet_the_cards_hide_their_handle_and_still_drag(family):
    """His answer 7: on the tablet no card draws its handle — the head takes
    its room, so the title stands where it stood — and the card still leaves
    by a drag on its head, through the card's own transition (the scrim's end
    is not it)."""
    tablet = _rules(CSS, TABLET)
    assert tablet[".sheet-handle"] == {"display": "none"}
    assert tablet[".add-gear-head"]["padding-top"] == tablet[".hqp-card-bar"]["padding-top"] == "calc(20 * var(--px))"
    t = family["tablet"]
    assert t["released"] == {"shown": True, "classes": "add-gear-overlay is-dragged is-settling", "offset": "1180px",
                             "isOpen": True}
    assert t["scrimEnd"] == {"isOpen": True}
    assert t["ended"] == {**GONE, "classes": "add-gear-overlay", "isOpen": False}


def test_every_sheet_with_a_handle_drags_through_its_own_close():
    """Every add-gear sheet the shell builds is wired to the drag right after
    its own close is made, and the name's card too — none left without it,
    none with a second gesture."""
    opened = len(re.findall(r"overlay\.className = 'add-gear-overlay", SHELL))
    wired = [(m.end(), m.group(1)) for m in re.finditer(r"\n\s*addGearDrag\(overlay, ([^\n]+)\);", SHELL)]
    assert opened == len(wired) - 1 == 21      # the terms are wired twice: asking, and accepted
    card = "sheetDrag(overlay, { card: '.hqp-card', zone: '.sheet-handle, .hqp-card-bar', close });"
    assert card in SHELL
    wired.append((SHELL.index(card) + len(card), "close"))
    assert SHELL.count("sheetDrag(") == 5      # its definition, Now Playing, More, the helper, the card
    not_now = "() => reply(overlay.querySelector('[data-answer=\"not_now\"]'))"
    for at, close in wired:
        if close == not_now:                   # the asking terms: Not now's own answer, as its button gives it
            assert "buttons.forEach(btn => btn.addEventListener('click', () => reply(btn)));" in SHELL[at - 400:at]
            continue
        # the × the opener wires next runs the same close
        x = re.search(r"\[data-(?:cancel|close)\]'\)(?:\.forEach\(b => b\.addEventListener\('click', (.+)\)\);"
                      r"|\.addEventListener\('click', (.+)\);)\n", SHELL[at:at + 600])
        assert x and (x.group(1) or x.group(2)) == close, (close, SHELL[at:at + 200])
