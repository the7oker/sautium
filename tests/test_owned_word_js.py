"""What shows the owner's library follows the node's word that his files
changed (`owned`, B-542: the 0.3.16 smoke's Home showed a first scan's albums
only after a reload), run under Node on a page that runs app-shell's code as
written (tests/dom_page.js), the tiles stood in for.

The word is a key: the first a page hears is the state it loaded in, a later,
other one asks again. Home's shelves ask their first page again and draw a
shelf again only where its answer differs — the rest of the screen, tile for
tile, stays as it was; New in my collection, hidden while the collection is
empty, comes in with the albums. Discovery's shuffle with no album follows the
word until its first albums come, then keeps its draw. An open album or artist
page asks its own payload again. A screen left is asked nothing; of two asks
of one payload close together only the later draws, whichever word asked; a
word said while a shelf's first page was on its way asks it again, and an ask
that failed is asked again at the next word, a reconnect's included. A page
of a shelf on its way when the shelf is drawn again lands nowhere. Skipped
where Node is not."""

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
    _function("_tileRendererFor"),
    _function("appendTilesBeforeSentinel"),
    _function("createPager"),
    _function("attachInfiniteScroll"),
    _function("renderHome"),
    _function("homeShelf"),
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
    el.textContent = item.id;
    return el;
  };
  const ctx = {
    window: win, document, console, Map, Set, WeakRef, JSON, Promise, Object, String, Error, URLSearchParams,
    IntersectionObserver,
    escapeHtml: s => String(s ?? ''),
    httpError: r => new Error('HTTP ' + r.status),
    markAlbumTile() {},
    renderAlbumTile: tile('album-tile', 'data-album-id'),
    renderArtistTile: tile('artist-tile', 'data-artist-id'),
    renderSessionTile: tile('album-tile', 'data-session-id'),
    renderMosaicTile: tile('mosaic-tile', 'data-album-id'),
    libraryWake: { onEvent: (name, fn) => { handlers[name] = fn; } },
    fetch: async url => {
      asked.push(url);
      // the answer as the node holds it when asked, however late it arrives
      const text = typeof answers[url] === 'string' ? answers[url] : JSON.stringify(answers[url]);
      if (gates[url] && gates[url].length) await gates[url].shift();
      if (fails[url]) { fails[url] -= 1; return { ok: false, status: 503 }; }
      return { ok: true, status: 200, text: async () => text, json: async () => JSON.parse(text) };
    },
  };
  vm.createContext(ctx);
  vm.runInContext(input.code + `
    this.__api = { renderHome, fetchShuffle, followReach, followOwned };`, ctx);
  return { win, document, ctx, api: ctx.__api, asked, handlers, answers, gates, fails, observers };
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
    const favTile = section('Favourite artists').querySelector('.home-row').children[0];
    const recTile = () => section('Recommendations').querySelector('.home-row').children[0];
    const recFirst = recTile();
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
    out.favKept = section('Favourite artists').querySelector('.home-row').children[0] === favTile;
    out.recRedrawn = recTile() !== recFirst;
    out.newPaging = p.observers.map(o => o.live);
    const newFirst = section('New in my collection').querySelector('.home-row').children[0];
    const recSecond = recTile();

    // a scan that changed nothing: asked again, nothing drawn
    owned('run.3'); await settle();
    out.sameAsked = p.asked.splice(0).length;
    out.sameKept = section('New in my collection').querySelector('.home-row').children[0] === newFirst
      && recTile() === recSecond && section('Favourite artists').querySelector('.home-row').children[0] === favTile;

    // the switch's word after the files' redraw: the answer is the one drawn, so nothing is drawn
    p.handlers.phantoms(phantoms(false)); await settle();
    out.placeAsked = p.asked.splice(0);
    out.placeKept = recTile() === recSecond;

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
                            "New in my collection": "hidden"}
    assert out["loadedAsked"] == []
    assert out["scanAsked"] == sorted([FAV, NEW, REC])
    assert out["scanned"] == {"Favourite artists": ["seed-artist"], "Recommendations": ["seed-album", "al2"],
                              "New in my collection": ["al2", "al1", "home-row-sentinel"]}
    assert out["favKept"] is True and out["recRedrawn"] is True
    assert out["newPaging"] == [True]


def test_a_scan_that_changed_nothing_draws_nothing(out):
    assert out["sameAsked"] == 3 and out["sameKept"] is True


def test_the_switchs_word_after_the_files_redraw_finds_the_answer_drawn(out):
    """Both followers of a shelf hold the text it shows, whichever word drew
    it: the place's switch moving asks, and the answer it gets is the one on
    the screen."""
    assert out["placeAsked"] == [REC] and out["placeKept"] is True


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


def test_the_page_hears_the_word_by_name_once():
    assert SHELL.count("libraryWake.onEvent('owned'") == 1
    home = _function("renderHome")
    assert "newSec.section.remove()" not in home
