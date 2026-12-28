"""What shows the owner's library follows the node's word that his files
changed (`owned`, B-542: the 0.3.16 smoke's Home showed a first scan's albums
only after a reload), run under Node on a page that runs app-shell's code as
written (tests/dom_page.js), the tiles stood in for.

The word is a key: the first a page hears is the state it loaded in, a later,
other one asks again. Home's shelves ask their first page again and draw a
shelf again only where its answer differs — the rest of the screen, tile for
tile, stays as it was, and in a shelf drawn again the tiles that came the same
and the person's place along the row; New in my collection, hidden while the collection is
empty, comes in with the albums. Discovery's shuffle with no album follows the
word until its first albums come, then keeps its draw. An open album or artist
page asks its own payload again. A screen left is asked nothing; of two asks
of one payload close together only the later draws, whichever word asked; a
word said while a shelf's first page was on its way asks it again, and an ask
that failed is asked again at the next word, a reconnect's included. A page
of a shelf on its way when the shelf is drawn again lands nowhere.

A Home with nothing on any shelf says what is missing and leads there
(B-586, F9: a node with no network at its first start stood with a dash
under its two headings), and follows the node's words until a shelf has
something; a shelf that could not be read says so in its row and is asked
again at the next connect. Skipped where Node is not."""

import json
import shutil
import subprocess

import pytest

from tests.conftest import REPO_ROOT

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")

SHELL = (REPO_ROOT / "backend" / "static" / "app-shell.js").read_text(encoding="utf-8")
PAGE = REPO_ROOT / "tests" / "dom_page.js"


def _between(start: str, end: str) -> str:
    at = SHELL.index(start)
    return SHELL[at:SHELL.index(end, at)]


def _function(head: str) -> str:
    at = SHELL.find(f"\n  function {head}(")
    start = (at if at >= 0 else SHELL.index(f"\n  async function {head}(")) + 1
    return SHELL[start:SHELL.index("\n  }\n", start) + len("\n  }")]


CODE = "\n".join([
    _between("  const _reachScreens = new Set();", "  // A follower's payload asked again"),
    _function("askAgain"),
    _between("  const _placeFollowers = new Set();", "  // The key the node last said"),
    _between("  const _ownedFollowers = new Set();", "  // `said`: a follower's new answer"),
    _function("albumTiles"),
    _function("askAlbumMarks"),
    _function("setAlbumMarks"),
    _function("followAlbumMarks"),
    _function("createHomeSection"),
    _function("fillHomeRow"),
    _function("tileOf"),
    _function("moveCover"),
    _function("_tileRendererFor"),
    _function("appendTilesBeforeSentinel"),
    _function("createPager"),
    _function("attachInfiniteScroll"),
    _function("renderHome"),
    _function("homeShelf"),
    _function("unreachableCopy"),
    _function("unansweredWords"),
    _between("  /* Why Home shows nothing, and the way", "  /* ---------- Discovery screen"),
    "  let _shuffleScroll = null;",
    _between("  const SHUFFLE_FIRST_URL", "  async function fetchShuffle("),
    _function("fetchShuffle"),
    _function("drawShuffle"),
])

DRIVER = r"""
'use strict';
const vm = require('node:vm');
const { Window } = require(process.argv[process.argv.length - 1]);
const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));

function page() {
  const win = new Window({ innerWidth: 360, innerHeight: 800 });
  const document = win.document;
  // a node is connected while the page's document holds it
  Object.defineProperty(Object.getPrototypeOf(document.createElement('div')), 'isConnected',
                        { get() { return document.contains(this); }, configurable: true });
  const asked = [], handlers = {}, answers = {}, gates = {}, fails = {}, observers = [];
  class IntersectionObserver {
    constructor(cb, opts) { this.cb = cb; this.live = true; observers.push(this); }
    observe() {}
    disconnect() { this.live = false; }
    fire() { this.cb([{ isIntersecting: true }]); }     // the row scrolled to its end
  }
  const tile = (cls, attr) => item => {
    const el = document.createElement('button');
    el.className = cls;
    if (item.id) el.setAttribute(attr, item.id);
    el.textContent = item.id + (item.year ? ' ' + item.year : '');
    if (item.cover) {
      const img = document.createElement('img');
      img.setAttribute('src', item.cover);
      el.appendChild(img);
    }
    return el;
  };
  const wakes = new Set(), acts = [], probes = [];
  win.Sautium = { auth: { clocksApart: () => null } };
  const ctx = {
    SETTINGS_ICONS: { vinyl: '' },
    navigate: to => acts.push('to ' + to),
    onceInFlight: (el, fn) => fn(),
    loadSeedAgain: () => acts.push('load'),
    Image: function () { probes.push(this); },
    window: win, document, console, Map, Set, WeakRef, JSON, Promise, Object, String, Error, URLSearchParams,
    IntersectionObserver,
    escapeHtml: s => String(s ?? ''),
    httpError: r => Object.assign(new Error('HTTP ' + r.status), { status: r.status }),
    markAlbumTile() {},
    renderAlbumTile: tile('album-tile', 'data-album-id'),
    renderArtistTile: tile('artist-tile', 'data-artist-id'),
    renderSessionTile: tile('album-tile', 'data-session-id'),
    renderMosaicTile: tile('mosaic-tile', 'data-album-id'),
    libraryWake: { onEvent: (name, fn) => { handlers[name] = fn; },
                   on: fn => { wakes.add(fn); return { abort: () => wakes.delete(fn) }; } },
    fetch: async url => {
      asked.push(url);
      // the answer as the node holds it when asked, however late it arrives
      const text = typeof answers[url] === 'string' ? answers[url] : JSON.stringify(answers[url]);
      if (gates[url] && gates[url].length) await gates[url].shift();
      if (fails[url] === 'silent') throw new TypeError('Failed to fetch');
      if (fails[url]) { fails[url] -= 1; return { ok: false, status: 503 }; }
      return { ok: true, status: 200, text: async () => text, json: async () => JSON.parse(text) };
    },
  };
  vm.createContext(ctx);
  vm.runInContext(input.code + `
    this.__api = { renderHome, fetchShuffle, followReach, followOwned };`, ctx);
  const wake = () => [...wakes].forEach(fn => fn());
  return { win, document, ctx, api: ctx.__api, asked, handlers, answers, gates, fails, observers, wakes, wake, acts, probes };
}
const settle = async () => { for (let i = 0; i < 5; i++) await new Promise(r => setImmediate(r)); };
const homeOn = p => {
  const root = p.document.createElement('div');
  p.document.body.appendChild(root);
  const section = title => [...root.querySelectorAll('.home-section')]
    .find(s => s.querySelector('.home-section-title').textContent === title);
  const tiles = title => section(title).hidden ? 'hidden'
    : [...section(title).querySelector('.home-row').children].map(el => el.textContent || el.className);
  return { root, section, tiles };
};

const HISTORY = '/api/home/listening-history?limit=20';
const FAV = '/api/home/favourite-artists?limit=100';
const NEW = '/api/home/new-in-library?limit=20';
const REC = '/api/home/recommendations?limit=20';
const SHUFFLE = '/api/discovery/shuffle?limit=14';
const PLACES = ['favourite_artists', 'recommendations'];
const phantoms = (rec = true) => ({ shown: { favourite_artists: true, recommendations: rec } });

(async () => {
  const out = {};

  // -- Home on a node with no music yet; a first scan ends
  {
    const p = page();
    const root = p.document.createElement('div');
    p.document.body.appendChild(root);
    Object.assign(p.answers, {
      [HISTORY]: { sessions: [], next_cursor: null },
      [FAV]: { artists: [{ id: 'seed-artist' }] },
      [NEW]: { albums: [], next_cursor: null },
      [REC]: { albums: [{ id: 'seed-album' }] },
    });
    await p.api.renderHome(root);
    const section = title => [...root.querySelectorAll('.home-section')]
      .find(s => s.querySelector('.home-section-title').textContent === title);
    const tiles = title => [...section(title).querySelector('.home-row').children]
      .map(el => el.textContent || el.className);
    const shown = () => Object.fromEntries([...root.querySelectorAll('.home-section')].map(s =>
      [s.querySelector('.home-section-title').textContent, s.hidden ? 'hidden' : tiles(s.querySelector('.home-section-title').textContent)]));
    out.fresh = shown();
    const draws = {};                                  // how often each shelf's row was filled again
    ['Favourite artists', 'Recommendations', 'New in my collection'].forEach(title => {
      const row = section(title).querySelector('.home-row');
      draws[title] = 0;
      row.replaceChildren = function (...tiles) {
        draws[title] += 1;
        Object.getPrototypeOf(this).replaceChildren.call(this, ...tiles);
      };
    });
    p.asked.splice(0);
    const owned = key => p.handlers.owned({ key });
    p.handlers.phantoms(phantoms());                   // the switches the page loaded in
    owned('run.1'); await settle();                    // the key the page loaded in
    owned('run.1'); await settle();                    // a reconnect that missed nothing
    out.loadedAsked = p.asked.splice(0);

    // the scan's end: his albums, and Recommendations' cold start leads with them
    p.answers[NEW] = { albums: [{ id: 'al2' }, { id: 'al1' }],
                       next_cursor: { before: 't', before_arrived: 't', before_id: 'al1' } };
    p.answers[REC] = { albums: [{ id: 'seed-album' }, { id: 'al2' }] };
    owned('run.2'); await settle();
    out.scanAsked = p.asked.splice(0).sort();
    out.scanned = shown();
    out.scanDraws = { ...draws };
    out.newPaging = p.observers.map(o => o.live);

    // a scan that changed nothing: asked again, nothing drawn
    owned('run.3'); await settle();
    out.sameAsked = p.asked.splice(0).length;
    out.sameDraws = { ...draws };

    // the switch's word after the files' redraw: the answer is the one drawn, so nothing is drawn
    p.handlers.phantoms(phantoms(false)); await settle();
    out.placeAsked = p.asked.splice(0);
    out.placeDraws = { ...draws };

    // a later scan: one more album, the last page; its paging started again
    p.answers[NEW] = { albums: [{ id: 'al3' }, { id: 'al2' }, { id: 'al1' }], next_cursor: null };
    owned('run.4'); await settle();
    p.asked.splice(0);
    out.later = tiles('New in my collection');
    out.laterPaging = p.observers.map(o => o.live);

    // files removed to none: the shelf hides again
    p.answers[NEW] = { albums: [], next_cursor: null };
    owned('run.5'); await settle();
    p.asked.splice(0);
    out.emptiedHidden = section('New in my collection').hidden;

    // the screen left: nothing is asked
    root.replaceChildren();
    owned('run.6'); await settle();
    out.leftAsked = p.asked.splice(0);
  }

  // -- Discovery's shuffle with no album follows until its first albums, then keeps its draw
  {
    const p = page();
    const screen = p.document.createElement('div');
    screen.innerHTML = '<div id="discoveryShuffleRow"></div>';
    p.document.body.appendChild(screen);
    const row = screen.querySelector('#discoveryShuffleRow');
    p.answers[SHUFFLE] = { albums: [], next_cursor: null };
    await p.api.fetchShuffle(screen);
    out.shuffleEmpty = row.textContent;
    p.asked.splice(0);
    p.handlers.owned({ key: 'run.1' }); await settle();
    p.answers[SHUFFLE] = { albums: [{ id: 's1' }, { id: 's2' }], next_cursor: { seed: 7, offset: 14 } };
    p.handlers.owned({ key: 'run.2' }); await settle();
    out.shuffleAsked = p.asked.splice(0);
    out.shuffleDrawn = [...row.children].map(el => el.textContent || el.className);
    out.shufflePaging = p.observers.map(o => o.live);
    p.answers[SHUFFLE] = { albums: [{ id: 's9' }], next_cursor: null };
    p.handlers.owned({ key: 'run.3' }); await settle();
    out.shuffleKeptAsked = p.asked.splice(0);
    out.shuffleKept = [...row.children].map(el => el.textContent || el.className);
  }

  // -- an open album or artist page asks its own payload again; a row of marks is no page
  {
    const p = page();
    const artist = p.document.createElement('div');
    const marks = p.document.createElement('div');
    p.document.body.append(artist, marks);
    artist.dataset.creditsOf = 'a1';
    const drawn = [];
    p.api.followReach(artist, '/api/artists/a1', 'A0', t => drawn.push(t));
    p.api.followReach(marks, async () => { p.asked.push('marks'); return 'M'; }, null, () => drawn.push('marks'));
    p.answers['/api/artists/a1'] = 'A1';
    p.handlers.owned({ key: 'run.1' }); await settle();
    p.handlers.owned({ key: 'run.2' }); await settle();
    out.screenAsked = p.asked.splice(0);
    out.pageDrawn = drawn;
  }

  // -- two words close together: only the later ask draws, whichever answer comes first
  {
    const p = page();
    const el = p.document.createElement('div');
    p.document.body.appendChild(el);
    const drawn = [];
    p.api.followOwned(el, '/api/x', 'T0', t => drawn.push(t), null);
    p.handlers.owned({ key: 'run.1' });
    let first, second;
    p.gates['/api/x'] = [new Promise(r => { first = r; }), new Promise(r => { second = r; })];
    p.answers['/api/x'] = 'T1';
    p.handlers.owned({ key: 'run.2' });
    await settle();
    p.answers['/api/x'] = 'T2';
    p.handlers.owned({ key: 'run.3' });
    await settle();
    second(); await settle();
    first(); await settle();
    out.raceDrawn = drawn;
  }

  // -- the owned and the place follower of one shelf ask close together: the later ask draws
  {
    const p = page();
    const home = homeOn(p);
    Object.assign(p.answers, {
      [HISTORY]: { sessions: [], next_cursor: null }, [FAV]: { artists: [{ id: 'ar1' }] },
      [NEW]: { albums: [], next_cursor: null }, [REC]: { albums: [{ id: 'first' }] },
    });
    await p.api.renderHome(home.root);
    p.handlers.phantoms(phantoms());
    p.handlers.owned({ key: 'run.1' });
    let ownedAsk, placeAsk;
    p.gates[REC] = [new Promise(r => { ownedAsk = r; }), new Promise(r => { placeAsk = r; })];
    p.answers[REC] = { albums: [{ id: 'before-the-switch' }] };
    p.handlers.owned({ key: 'run.2' }); await settle();
    p.answers[REC] = { albums: [{ id: 'after-the-switch' }] };
    p.handlers.phantoms(phantoms(false)); await settle();
    placeAsk(); await settle();
    ownedAsk(); await settle();
    out.crossDrawn = home.tiles('Recommendations');
  }

  // -- a scan ends while New in my collection's first page is on its way
  {
    const p = page();
    const home = homeOn(p);
    Object.assign(p.answers, {
      [HISTORY]: { sessions: [], next_cursor: null }, [FAV]: { artists: [{ id: 'ar1' }] },
      [NEW]: { albums: [], next_cursor: null }, [REC]: { albums: [{ id: 'r1' }] },
    });
    p.handlers.owned({ key: 'run.1' });                 // the page heard its key before Home
    let open;
    p.gates[NEW] = [new Promise(r => { open = r; })];
    const drawn = p.api.renderHome(home.root);
    await settle();
    p.answers[NEW] = { albums: [{ id: 'al1' }], next_cursor: null };
    p.handlers.owned({ key: 'run.2' }); await settle();
    open(); await drawn; await settle();
    out.onTheWayAsked = p.asked.filter(u => u === NEW).length;
    out.onTheWay = home.tiles('New in my collection');
  }

  // -- an ask that failed is asked again at the next word, the reconnect's same key included
  {
    const p = page();
    const el = p.document.createElement('div');
    p.document.body.appendChild(el);
    const drawn = [];
    p.handlers.owned({ key: 'run.1' });
    p.api.followOwned(el, '/api/y', 'Y0', t => drawn.push(t), 'run.1');
    p.answers['/api/y'] = 'Y1';
    p.fails['/api/y'] = 1;
    p.handlers.owned({ key: 'run.2' }); await settle();   // the node busy: the ask fails
    out.failedDrawn = drawn.slice();
    p.handlers.owned({ key: 'run.2' }); await settle();   // the stream's reconnect says the same key
    p.handlers.owned({ key: 'run.2' }); await settle();   // answered: nothing more is asked
    out.retryAsked = p.asked.splice(0);
    out.retryDrawn = drawn;
  }

  // -- a page of New in my collection on its way when the shelf is drawn again lands nowhere
  {
    const p = page();
    const home = homeOn(p);
    Object.assign(p.answers, {
      [HISTORY]: { sessions: [], next_cursor: null }, [FAV]: { artists: [{ id: 'ar1' }] },
      [NEW]: { albums: [{ id: 'al2' }, { id: 'al1' }],
               next_cursor: { before: 't', before_arrived: 't', before_id: 'al1' } },
      [REC]: { albums: [{ id: 'r1' }] },
    });
    await p.api.renderHome(home.root);
    p.handlers.owned({ key: 'run.1' });
    const PAGE2 = '/api/home/new-in-library?limit=20&before=t&before_arrived=t&before_id=al1';
    p.answers[PAGE2] = { albums: [{ id: 'old-page' }], next_cursor: null };
    let land;
    p.gates[PAGE2] = [new Promise(r => { land = r; })];
    p.observers[0].fire(); await settle();
    p.answers[NEW] = { albums: [{ id: 'al3' }, { id: 'al2' }],
                       next_cursor: { before: 'u', before_arrived: 'u', before_id: 'al2' } };
    p.handlers.owned({ key: 'run.2' }); await settle();
    land(); await settle();
    out.pageAsked = p.asked.includes(PAGE2);
    out.pageOnTheWay = home.tiles('New in my collection');
  }

  // -- a scan says its files several times over: what stands on the page stays there
  {
    const p = page();
    const home = homeOn(p);
    const at = (id, extra = {}) => ({ id, ...extra });
    const cursor = id => ({ before: id, before_arrived: id, before_id: id });
    const pageOf = id => `/api/home/new-in-library?limit=20&before=${id}&before_arrived=${id}&before_id=${id}`;
    Object.assign(p.answers, {
      [HISTORY]: { sessions: [], next_cursor: null }, [FAV]: { artists: [] }, [REC]: { albums: [] },
      [NEW]: { albums: [at('d', { cover: '/by-media/7' }), at('c')], next_cursor: cursor('c') },
      [pageOf('c')]: { albums: [at('b', { cover: '/by-media/9' }), at('a')], next_cursor: null },
    });
    await p.api.renderHome(home.root);
    p.handlers.owned({ key: 'run.1' });
    p.observers[0].fire(); await settle();              // the person pages along the row
    const row = home.root.querySelector('[data-album-id="d"]').parentElement;
    const before = Object.fromEntries([...row.children].map(t => [t.textContent, t]));
    // 100 a tile, the row scrolled so that `b` stands half past its left edge
    row.scrollLeft = 250;
    Object.getPrototypeOf(row).getBoundingClientRect = function () {
      const i = [...row.children].indexOf(this);
      return i < 0 ? { left: 0, right: 360 } : { left: 100 * i - row.scrollLeft, right: 100 * (i + 1) - row.scrollLeft };
    };
    Object.assign(p.answers, {
      [NEW]: { albums: [at('f'), at('e')], next_cursor: cursor('e') },
      [pageOf('e')]: { albums: [at('d', { cover: '/id/d' }), at('c', { year: 1970 })], next_cursor: cursor('c') },
      [pageOf('c')]: { albums: [at('b', { cover: '/by-media/9' })], next_cursor: cursor('b') },
      [pageOf('b')]: { albums: [at('a')], next_cursor: null },
    });
    p.asked.splice(0);
    p.handlers.owned({ key: 'run.2' }); await settle();
    const drawn = [...row.children];
    out.scan = { asked: p.asked.filter(u => u.includes('new-in-library')).length,
                 drawn: home.tiles('New in my collection'), at: row.scrollLeft,
                 same: drawn.filter(t => t === before[t.textContent]).map(t => t.textContent) };
    // the sleeve read since: the old picture stands until the new one is here
    const cover = () => before.d.querySelector('img').src || before.d.querySelector('img').getAttribute('src');
    out.scan.covers = [p.probes.map(i => i.src), cover()];
    p.probes[0].onload();
    out.scan.covers.push(cover());
    p.observers[p.observers.length - 1].fire(); await settle();   // the paging goes on where the answer ended
    out.scan.whole = home.tiles('New in my collection');
    // at the row's start nothing is held: what is new comes in there
    row.scrollLeft = 0;
    p.answers[NEW] = { albums: [at('g'), at('f')], next_cursor: cursor('f') };
    p.asked.splice(0);
    p.handlers.owned({ key: 'run.3' }); await settle();
    out.scan.start = { asked: p.asked.filter(u => u.includes('new-in-library')).length,
                       drawn: home.tiles('New in my collection'), at: row.scrollLeft };
  }

  // -- a Home with nothing on any shelf: what is missing, and the way there
  const WHY = '/api/home/empty';
  const nothing = p => Object.assign(p.answers, {
    [HISTORY]: { sessions: [], next_cursor: null }, [FAV]: { artists: [] },
    [NEW]: { albums: [], next_cursor: null }, [REC]: { albums: [] },
  });
  const cards = home => [...home.root.querySelectorAll('.empty-library')].map(c => ({
    text: c.querySelector('.empty-library-msg').textContent,
    button: c.querySelector('button') && c.querySelector('button').textContent,
    second: !!c.querySelector('.empty-cta.secondary') }));
  const shelves = home => [...home.root.querySelectorAll('.home-section')].filter(s => !s.hidden)
    .map(s => s.querySelector('.home-section-title').textContent);
  const reached = p => p.win.dispatchEvent({ type: 'sautium:reached' });
  // the shelf the card stands under
  const whyAfter = home => {
    const at = [...home.root.children[0].children], i = at.findIndex(el => el.className === 'home-why');
    return i > 1 ? at[i - 1].querySelector('.home-section-title').textContent : null;
  };
  {
    const p = page();
    const home = homeOn(p);
    nothing(p);
    p.answers[WHY] = { own: 'none', curated: 'missing' };
    p.handlers.owned({ key: 'run.1' });
    // while one shelf of the four, and then the reason, are on their way, no word is drawn
    let last, reason;
    p.gates[REC] = [new Promise(r => { last = r; })];
    p.gates[WHY] = [new Promise(r => { reason = r; })];
    const drawn = p.api.renderHome(home.root); await settle();
    out.beforeKnown = { cards: cards(home), whyAsked: p.asked.includes(WHY) };
    last(); await drawn; await settle();
    out.beforeReason = { cards: cards(home), shelves: shelves(home) };
    reason(); await settle();
    out.bare = { cards: cards(home), shelves: shelves(home) };
    home.root.querySelectorAll('.empty-library button').forEach(b => b.click());
    out.bareLeads = p.acts.splice(0);
    // the curated albums load after the tap; then a folder's scan runs beside them
    p.answers[WHY] = { own: 'none', curated: 'loading' };
    p.win.dispatchEvent({ type: 'sautium:notices-changed' }); await settle();
    out.loading = cards(home);
    p.answers[WHY] = { own: 'reading', curated: 'loading' };
    p.wake(); await settle();
    out.both = cards(home);
    // they are in: the shelves they fill ask again, and his own music's words stay under them
    p.asked.splice(0);
    p.answers[WHY] = { own: 'reading', curated: 'here' };
    p.answers[FAV] = { artists: [{ id: 'seed-artist' }] };
    p.answers[REC] = { albums: [{ id: 'seed-album' }] };
    p.win.dispatchEvent({ type: 'sautium:notices-changed' }); await settle();
    out.landed = { asked: p.asked.splice(0).sort(), cards: cards(home), shelves: shelves(home), follows: p.wakes.size };
  }
  // -- the curated albums alone on a node with no music of its own (B-703): called what they are, with
  //    the way to his music, until something of his own is on a shelf
  {
    const p = page();
    const home = homeOn(p);
    nothing(p);
    Object.assign(p.answers, { [FAV]: { artists: [{ id: 'seed-artist' }] }, [REC]: { albums: [{ id: 'seed-album' }] },
                               [WHY]: { own: 'none', curated: 'here' } });
    p.handlers.owned({ key: 'run.1' });
    let last;
    p.gates[HISTORY] = [new Promise(r => { last = r; })];
    const drawn = p.api.renderHome(home.root); await settle();
    out.samplesBefore = { cards: cards(home), shelves: shelves(home), whyAsked: p.asked.includes(WHY) };
    last(); await drawn; await settle();
    out.samples = { cards: cards(home), shelves: shelves(home), asked: p.asked.splice(0).sort(),
                    after: whyAfter(home) };
    home.root.querySelectorAll('.empty-library button').forEach(b => b.click());
    out.samplesLead = p.acts.splice(0);
    p.answers[WHY] = { own: 'reading', curated: 'here' };
    p.wake(); await settle();
    out.samplesReading = cards(home);
    // the files' word: while the shelves are asked again the card stands; his first album takes its place
    let land;
    p.gates[NEW] = [new Promise(r => { land = r; })];
    p.answers[NEW] = { albums: [{ id: 'al1' }], next_cursor: null };
    p.handlers.owned({ key: 'run.2' }); await settle();
    out.samplesAsked = cards(home);
    land(); await settle();
    out.samplesGone = { cards: cards(home), shelves: shelves(home), follows: p.wakes.size };
  }
  // -- one who listens and owns nothing: no word about samples, none about a folder
  {
    const p = page();
    const home = homeOn(p);
    nothing(p);
    Object.assign(p.answers, { [FAV]: { artists: [{ id: 'seed-artist' }] }, [REC]: { albums: [{ id: 'seed-album' }] },
                               [HISTORY]: { sessions: [{ id: 's1' }], next_cursor: null }, [WHY]: { own: 'none', curated: 'here' } });
    await p.api.renderHome(home.root); await settle();
    out.listener = { cards: cards(home), whyAsked: p.asked.includes(WHY) };
  }
  // -- each of its states
  {
    out.states = {};
    for (const [own, curated] of [['reading', 'missing'], ['reading', 'stopped'], ['unread', null], ['nothing', 'stopped'],
                                  ['nothing', 'here'], ['none', 'here'], ['none', 'waiting'], ['reading', 'waiting']]) {
      const p = page();
      const home = homeOn(p);
      nothing(p);
      p.answers[WHY] = { own, curated };
      await p.api.renderHome(home.root); await settle();
      out.states[own + '/' + curated] = cards(home);
    }
  }
  // -- his music came in after the shelves were read: they are read again, and nothing is said first
  {
    const p = page();
    const home = homeOn(p);
    nothing(p);
    p.answers[WHY] = { own: 'here', curated: 'missing' };
    let ask;
    p.gates[NEW] = [Promise.resolve(), new Promise(r => { ask = r; })];
    await p.api.renderHome(home.root);
    p.answers[NEW] = { albums: [{ id: 'al1' }], next_cursor: null }; await settle();
    out.cameIn = { before: cards(home) };
    ask(); await settle();
    Object.assign(out.cameIn, { after: cards(home), shelves: shelves(home), follows: p.wakes.size });
  }
  // -- a scan's words come several a second: one ask at a time, and one more for those that came meanwhile
  {
    const p = page();
    const home = homeOn(p);
    nothing(p);
    p.answers[WHY] = { own: 'reading', curated: null };
    await p.api.renderHome(home.root); await settle();
    p.asked.splice(0);
    let first;
    p.gates[WHY] = [new Promise(r => { first = r; })];
    p.wake(); p.wake(); p.wake(); await settle();
    out.burst = [p.asked.splice(0).length];
    first(); await settle();
    out.burst.push(p.asked.splice(0).length);
  }
  // -- left: the next word lets go and asks nothing
  {
    const p = page();
    const home = homeOn(p);
    nothing(p);
    p.answers[WHY] = { own: 'none', curated: null };
    await p.api.renderHome(home.root); await settle();
    home.root.replaceChildren();
    p.asked.splice(0);
    p.wake(); reached(p); await settle();
    out.leftWhy = { asked: p.asked.splice(0), follows: p.wakes.size };
  }
  // -- a node that does not answer: said once, and read again at the connect that follows — or, before
  //    the stream is back, at the node's first sign
  for (const [how, word] of [['connect', p => p.handlers.owned({ key: 'run.1' })], ['sign', reached]]) {
    const p = page();
    const home = homeOn(p);
    nothing(p);
    [HISTORY, FAV, NEW, REC].forEach(u => { p.fails[u] = 'silent'; });
    p.handlers.owned({ key: 'run.1' });
    await p.api.renderHome(home.root); await settle();
    out.silent = { cards: cards(home), shelves: shelves(home), whyAsked: p.asked.includes(WHY) };
    [HISTORY, FAV, NEW, REC].forEach(u => { delete p.fails[u]; });
    p.answers[HISTORY] = { sessions: [{ id: 's1' }], next_cursor: null };
    p.answers[NEW] = { albums: [{ id: 'al1' }], next_cursor: null };
    p.asked.splice(0);
    word(p); await settle();
    out['back by ' + how] = { asked: p.asked.splice(0).sort(), cards: cards(home), shelves: shelves(home),
                              history: home.tiles('Listening history'), fresh: home.tiles('New in my collection') };
    reached(p); await settle();                         // all read: the sign asks nothing more
    out['quiet by ' + how] = p.asked.splice(0);
    p.handlers.owned({ key: 'run.2' }); await settle();
    out['letGo by ' + how] = p.asked.splice(0).sort();
  }
  // -- one shelf of the four refused: its row says why, the others stand
  {
    const p = page();
    const home = homeOn(p);
    nothing(p);
    p.answers[NEW] = { albums: [{ id: 'al1' }], next_cursor: null };
    p.fails[REC] = 2;
    p.handlers.owned({ key: 'run.1' });
    await p.api.renderHome(home.root); await settle();
    out.oneRefused = { cards: cards(home), shelves: shelves(home), said: home.tiles('Recommendations') };
  }

  process.stdout.write(JSON.stringify(out));
})().catch(e => { console.error(e); process.exit(1); });
"""


FAV = "/api/home/favourite-artists?limit=100"
NEW = "/api/home/new-in-library?limit=20"
REC = "/api/home/recommendations?limit=20"


@pytest.fixture(scope="module")
def out() -> dict:
    proc = subprocess.run([NODE, "-e", DRIVER, str(PAGE)], input=json.dumps({"code": CODE}),
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_a_first_scans_albums_come_to_home_at_the_scans_end(out):
    """The collection's shelf is on the screen, hidden, while it is empty; the
    word that the owner's files changed asks each shelf again, and New in my
    collection comes in with his albums and its paging; the shelf whose
    answer is the same is not drawn again, tile for tile."""
    assert out["fresh"] == {"Favourite artists": ["seed-artist"], "Recommendations": ["seed-album"],
                            "New in my collection": "hidden", "Listening history": "hidden"}
    assert out["loadedAsked"] == []
    assert out["scanAsked"] == sorted([FAV, NEW, REC])
    assert out["scanned"] == {"Favourite artists": ["seed-artist"], "Recommendations": ["seed-album", "al2"],
                              "New in my collection": ["al2", "al1", "home-row-sentinel"],
                              "Listening history": "hidden"}
    assert out["scanDraws"] == {"Favourite artists": 0, "Recommendations": 1, "New in my collection": 1}
    assert out["newPaging"] == [True]


def test_a_scan_that_changed_nothing_draws_nothing(out):
    assert out["sameAsked"] == 3 and out["sameDraws"] == out["scanDraws"]


def test_the_switchs_word_after_the_files_redraw_finds_the_answer_drawn(out):
    """Both followers of a shelf hold the text it shows, whichever word drew
    it: the place's switch moving asks, and the answer it gets is the one on
    the screen."""
    assert out["placeAsked"] == [REC] and out["placeDraws"] == out["scanDraws"]


def test_a_later_scan_draws_the_shelf_again_and_its_old_paging_lets_go(out):
    assert out["later"] == ["al3", "al2", "al1"]
    assert out["laterPaging"] == [False]
    assert out["emptiedHidden"] is True


def test_a_screen_left_is_asked_nothing(out):
    assert out["leftAsked"] == []


def test_discoverys_empty_shuffle_gives_way_to_the_first_albums_and_then_keeps_its_draw(out):
    assert out["shuffleEmpty"] == "No albums in library yet."
    assert out["shuffleAsked"] == ["/api/discovery/shuffle?limit=14"]
    assert out["shuffleDrawn"] == ["s1", "s2", "home-row-sentinel"]
    assert out["shufflePaging"] == [True]
    assert out["shuffleKeptAsked"] == [] and out["shuffleKept"] == ["s1", "s2", "home-row-sentinel"]


def test_an_open_album_or_artist_page_asks_its_own_payload_again(out):
    assert out["screenAsked"] == ["/api/artists/a1"]
    assert out["pageDrawn"] == ["A1"]


def test_of_two_asks_close_together_only_the_later_draws(out):
    assert out["raceDrawn"] == ["T2"]


def test_of_a_shelfs_owned_and_place_asks_the_later_draws_whichever_word_asked(out):
    """The files' word asks Recommendations, then the owner moves its place's
    switch: the switch's answer, come first, is drawn, and the files' ask,
    made before the switch moved, arrives last and draws nothing."""
    assert out["crossDrawn"] == ["after-the-switch"]


def test_a_word_said_while_a_shelfs_first_page_was_on_its_way_asks_it_again(out):
    assert out["onTheWayAsked"] == 2
    assert out["onTheWay"] == ["al1"]


def test_an_ask_that_failed_is_asked_again_at_the_reconnects_word(out):
    """A first scan's end that met a busy node still comes in without a
    reload: the stream's reconnect says the same key, and the follower whose
    ask under it was never answered asks again."""
    assert out["failedDrawn"] == []
    assert out["retryAsked"] == ["/api/y", "/api/y"]
    assert out["retryDrawn"] == ["Y1"]


def test_a_page_on_its_way_when_the_shelf_is_drawn_again_lands_nowhere(out):
    assert out["pageAsked"] is True
    assert out["pageOnTheWay"] == ["al3", "al2", "home-row-sentinel"]


def test_a_shelf_drawn_again_keeps_its_tiles_and_the_persons_place_in_it(out):
    """A scan says its files several times over (FIRST-HOUR-1): each time
    every tile was made anew, its cover loaded again, and a row paged along
    fell back to its first page."""
    scan = out["scan"]
    assert (scan["asked"], scan["drawn"]) == (3, ["f", "e", "d", "c 1970", "b", "home-row-sentinel"])
    assert scan["at"] == 450                                # `b` where it stood, two albums come in before it
    assert scan["same"] == ["d", "b"]                       # `c` came different
    assert scan["covers"] == [["/id/d"], "/by-media/7", "/id/d"]
    assert scan["whole"] == ["f", "e", "d", "c 1970", "b", "a"]
    assert scan["start"] == {"asked": 1, "drawn": ["g", "f", "home-row-sentinel"], "at": 0}


def test_the_page_hears_the_word_by_name_once():
    assert SHELL.count("libraryWake.onEvent('owned'") == 1
    home = _function("renderHome")
    assert "newSec.section.remove()" not in home


NO_FOLDER = {"text": "No music folder yet. Add one and your albums appear here; your files are only ever read.",
             "button": "Add your music", "second": False}
MISSING = {"text": "The curated albums Home begins with are not here yet. They are downloaded once, over the Internet.",
           "button": "Download them now", "second": True}
READING = {"text": "Reading your music folder — your albums appear here as they are found.", "button": None, "second": False}
WAITING = {"text": "The curated albums Home begins with are not here yet: this node has no connection to the "
                   "Internet. They load by themselves once it has one.", "button": None, "second": False}
LOADING = {"text": "The curated albums are loading — they appear here when they are in.", "button": None, "second": False}


def test_an_empty_home_says_what_is_missing_and_leads_there(out):
    assert out["bare"] == {"shelves": [], "cards": [NO_FOLDER, MISSING]}
    assert out["bareLeads"] == ["to more/library", "load"]
    states = {k: [(c["text"], c["button"], c["second"]) for c in v] for k, v in out["states"].items()}
    nothing = ("No music was found in your music folder.", "Open Library", False)
    assert states["unread/null"] == [("Your music folder has not been read yet.", "Open Library", False)]
    assert states["nothing/stopped"] == [
        nothing, ("The curated albums Home begins with did not finish loading.", "Load again", True)]
    assert states["nothing/here"] == [nothing]
    assert out["states"]["none/here"] == [NO_FOLDER]


def test_a_button_stands_only_where_nothing_will_change_without_the_person(out):
    """The owner's rule (2026-12-23): while a scan or the curated albums'
    import is under way, its words stand alone, with no button beside them —
    the albums that come in would take its place under the finger."""
    assert out["states"]["reading/missing"] == out["states"]["reading/stopped"] == [READING]
    assert out["loading"] == [LOADING]
    assert out["both"] == [READING, LOADING]
    # those that wait for the network load by themselves too; his own music needs none
    assert out["states"]["none/waiting"] == [NO_FOLDER, WAITING]
    assert out["states"]["reading/waiting"] == [READING]


def test_nothing_is_drawn_on_an_empty_home_before_its_state_is_known(out):
    """No card replaced by another as the answers come in: none while a shelf
    is still asked, none before the reason is known, and none at all where
    his music came in after the shelves were read."""
    assert out["beforeKnown"] == {"cards": [], "whyAsked": False}
    assert out["beforeReason"] == {"cards": [], "shelves": []}
    assert out["cameIn"] == {"before": [], "after": [], "shelves": ["New in my collection"], "follows": 0}


SAMPLES = " The artists and albums above are samples that come with Sautium."


def test_an_empty_home_follows_the_nodes_words_until_a_shelf_has_something(out):
    """No polling: a word of the library or of the notices asks again. The
    curated albums in, the shelves they fill are asked, and what is left to
    say is of his own music; a Home that was left asks nothing."""
    assert out["landed"] == {"asked": ["/api/home/empty", "/api/home/empty", FAV, NEW, REC],
                             "cards": [{**READING, "text": READING["text"] + SAMPLES}], "follows": 1,
                             "shelves": ["Favourite artists", "Recommendations"]}
    assert out["burst"] == [1, 1]
    assert out["leftWhy"] == {"asked": [], "follows": 0}


def test_a_home_of_the_curated_albums_alone_calls_them_samples_and_leads_to_his_music(out):
    """A full node without music showed strangers as "Favourite artists",
    with no word that they are samples and no way to add music (B-703). The
    card comes once his music and his listening are known to be nowhere,
    under what is drawn, and stands until his own is on a shelf."""
    both = ["Favourite artists", "Recommendations"]
    assert out["samplesBefore"]["cards"] == [] and out["samplesBefore"]["whyAsked"] is False
    assert out["samples"] == {"cards": [{**NO_FOLDER, "text": NO_FOLDER["text"] + SAMPLES}], "shelves": both,
                              "after": "Recommendations",
                              "asked": ["/api/home/empty", FAV, "/api/home/listening-history?limit=20", NEW, REC]}
    assert out["samplesLead"] == ["to more/library"]
    assert out["samplesReading"] == out["samplesAsked"] == [{**READING, "text": READING["text"] + SAMPLES}]
    assert out["samplesGone"] == {"cards": [], "shelves": both + ["New in my collection"], "follows": 0}


def test_one_who_listens_and_owns_nothing_is_told_nothing_of_samples(out):
    assert out["listener"] == {"cards": [], "whyAsked": False}


@pytest.mark.parametrize("how", ["connect", "sign"])
def test_a_home_that_could_not_be_read_says_so_and_is_read_when_the_node_is_back(out, how):
    """Never "you own nothing": all four unread is said once, and nobody asks
    a silent node why. "Reconnecting…" ends for certain: the connect's word
    asks each again, and so does the node's first sign. The history, which
    does not follow the files, lets go once it is read."""
    assert out["silent"]["shelves"] == [] and out["silent"]["whyAsked"] is False
    assert [c["text"] for c in out["silent"]["cards"]] == ["The node is not answering right now — reconnecting…"]
    assert out[f"back by {how}"] == {
        "asked": sorted([FAV, NEW, REC, "/api/home/listening-history?limit=20"]), "cards": [],
        "shelves": ["New in my collection", "Listening history"], "history": ["s1"], "fresh": ["al1"]}
    assert out[f"quiet by {how}"] == []
    assert out[f"letGo by {how}"] == sorted([FAV, NEW, REC])


def test_one_shelf_refused_says_why_in_its_own_row(out):
    assert out["oneRefused"] == {"cards": [], "shelves": ["Recommendations", "New in my collection"],
                                 "said": ["The node answered with an error (HTTP 503)."]}
