"""Where music beyond the library shows, in the Web UI (PHANTOM-PLACES-1,
B-425), run under Node on a page that runs app-shell's code as written
(tests/dom_page.js): More › Beyond your library holds Discover new, the
Library's figures, then one switch per place under the heading of the screen
it is on, in the order of use, with the line that says what a switch does
above them — never inside the figures; Discover new off shows every
place off and disabled, painted in place, each keeping its own wish; a tap
writes the place's own key alone; the node's `phantoms` word paints the
switches in place; a page that shows a place asks it again when the word
moves that place, and redraws only where the answer differs; and Discovery
off offers no MusicBrainz. Skipped where Node is not."""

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
    _between("  const _writeChains = new Map();", "  /* Per-key freshness for refreshers"),
    _function("_paintSwitch"),
    _function("settingsGroup"),
    _function("_statCell"),
    _between("  function _phantomEmpty(ph) {", "  async function _fetchPhantoms() {"),
    _function("askAgain"),
    _between("  const _placeFollowers = new Set();", "  // The key the node last said"),
    _function("applyMbOffered"),
])

DRIVER = r"""
'use strict';
const vm = require('node:vm');
const { Window } = require(process.argv[process.argv.length - 1]);
const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));

function page() {
  const win = new Window({ innerWidth: 360, innerHeight: 800 });
  const document = win.document;
  const puts = [], asked = [], handlers = {}, answers = {};
  const ctx = {
    window: win, document, console, Map, Set, WeakRef, JSON, Promise, Object, String,
    escapeProfileHtml: s => String(s ?? ''),
    fmtNum: n => String(n), fmtBytes: n => `${n} B`,
    noticeState: () => '', demoRuntimeMissingHtml: () => '',
    onceInFlight: (el, fn) => fn(), checkProviderAgain() {}, loadSeedAgain() {},
    notices: { toast() {} },
    libraryWake: { onEvent: (name, fn) => { handlers[name] = fn; } },
    updateSearchScopeUi: screen => { screen.dataset.scopeUi = screen._filters.scope; },
    fetch: async (url, opts) => {
      if (opts && opts.method === 'PUT') { puts.push(JSON.parse(opts.body)); return { ok: true }; }
      asked.push(url);
      return { ok: true, text: async () => answers[url] };
    },
  };
  vm.createContext(ctx);
  vm.runInContext(input.code + `
    this.__api = { _phantomBlockHTML, _wirePhantoms, _paintSaid, followPlaces, applyMbOffered, _writeChains };`, ctx);
  return { win, document, ctx, api: ctx.__api, puts, asked, handlers, answers };
}
const settle = () => new Promise(r => setImmediate(r));
// the element connected to the page's body (askAgain draws only on a page shown)
const connected = (p, el) => { p.document.body.appendChild(el); Object.defineProperty(el, 'isConnected', { get: () => p.document.body.contains(el) }); return el; };

const PLACES = ['favourite_artists', 'recommendations', 'similar_tracks', 'similar_artists', 'missing_albums',
                'popular_tracks', 'similar_albums', 'genre_artists', 'discovery', 'assistant'];
const state = (enabled, places = {}, radio = true) => {
  const wishes = Object.fromEntries(PLACES.map(p => [p, places[p] ?? true]));
  return { enabled, radio_streamed: radio, places: wishes,
           shown: Object.fromEntries(PLACES.map(p => [p, enabled && wishes[p]])),
           albums: 3, tracks: 30, artists: 2, genres: 1, size_bytes: 10, enrichment: {}, prune: {} };
};
const toggles = root => [...root.querySelectorAll('[data-action="place-toggle"]')].map(el => ({
  place: el.dataset.place, on: el.classList.contains('on'), disabled: el.disabled, want: el.dataset.want }));
const labels = html => [...html.matchAll(/profile-group-label">([^<]+)</g)].map(m => m[1]);

(async () => {
  const out = {};

  // -- the screen's order: Discover new, the Library's figures, the line, the places by screen, the rest
  {
    const p = page();
    const html = p.api._phantomBlockHTML(state(true, { similar_albums: false }));
    out.order = labels(html);
    const block = p.document.createElement('div');
    block.innerHTML = html;
    out.onRows = toggles(block);
    out.masterAt = html.indexOf('data-action="phantom-toggle"');
    out.firstPlaceAt = html.indexOf('data-action="place-toggle"');
    out.libraryAt = html.indexOf('profile-group-label">Library<');
    out.lineAt = html.indexOf('data-phantom-places-line');
    out.homeAt = html.indexOf('profile-group-label">Home<');
    out.radioLabel = html.includes('<span class="form-label">Radio and Play similar</span>');
    out.onLine = block.querySelector('[data-phantom-places-line]').textContent;
  }

  // -- Discover new off: drawn off and disabled, each keeping its wish
  {
    const p = page();
    const block = p.document.createElement('div');
    block.innerHTML = p.api._phantomBlockHTML(state(false, { assistant: false }));
    out.offRows = toggles(block);
    out.offLine = block.querySelector('[data-phantom-places-line]').textContent;
  }

  // -- taps: a place writes its own key; Discover new repaints the places in place
  {
    const p = page();
    const root = connected(p, p.document.createElement('div'));
    root.innerHTML = `<div data-phantom-block>${p.api._phantomBlockHTML(state(true, { popular_tracks: false }))}</div>`;
    p.api._wirePhantoms(root);
    const block = root.querySelector('[data-phantom-block]');
    const row = place => block.querySelector(`[data-place="${place}"]`);
    row('similar_artists').click(); await settle();
    row('popular_tracks').click(); await settle();
    row('radio').click(); await settle();
    out.tapPuts = p.puts.splice(0);
    out.afterTaps = toggles(block).filter(t => ['similar_artists', 'popular_tracks', 'radio'].includes(t.place));
    block.querySelector('[data-action="phantom-toggle"]').click(); await settle();
    out.masterPut = p.puts.splice(0);
    out.masterOff = toggles(block);
    out.masterOffLine = block.querySelector('[data-phantom-places-line]').textContent;
    block.querySelector('[data-action="phantom-toggle"]').click(); await settle();
    out.masterOn = toggles(block);
    out.sameBlock = root.querySelector('[data-phantom-block]') === block;
  }

  // -- the node's word painted in place; a write in flight keeps its intent
  {
    const p = page();
    const block = p.document.createElement('div');
    block.innerHTML = p.api._phantomBlockHTML(state(true));
    p.api._writeChains.set('phantoms.discovery', Promise.resolve());
    p.api._paintSaid(block, state(true, { genre_artists: false, discovery: false }, false));
    out.said = toggles(block).filter(t => ['genre_artists', 'discovery', 'radio', 'assistant'].includes(t.place));
    p.api._writeChains.clear();
    p.api._paintSaid(block, state(false));
    out.saidOff = { master: block.querySelector('[data-action="phantom-toggle"]').classList.contains('on'),
                    rows: toggles(block).every(t => !t.on && t.disabled) };
  }

  // -- a page follows its places: asked again when its place moves, redrawn where the answer differs
  {
    const p = page();
    const artist = connected(p, p.document.createElement('section'));
    const genre = connected(p, p.document.createElement('section'));
    const drawn = [];
    p.answers['/api/artists/a'] = 'A0';
    p.answers['/api/genres/g'] = 'G0';
    p.api.followPlaces(artist, ['similar_artists', 'missing_albums'], '/api/artists/a', 'A0', t => drawn.push(['artist', t]));
    p.api.followPlaces(genre, ['genre_artists'], '/api/genres/g', 'G0', t => drawn.push(['genre', t]));
    const word = p.handlers.phantoms;
    word(state(true)); await settle();                                  // the state the page loaded in
    out.firstAsked = p.asked.splice(0);
    word(state(true, { recommendations: false })); await settle();      // none of theirs moved
    out.otherAsked = p.asked.splice(0);
    p.answers['/api/artists/a'] = 'A1';
    word(state(true, { recommendations: false, similar_artists: false })); await settle();
    out.movedAsked = p.asked.splice(0);
    word(state(false)); await settle();                                 // every place moved; the artist's answer as drawn
    out.allAsked = p.asked.splice(0).sort();
    out.drawn = drawn;
    genre.remove();
    word(state(true)); await settle();
    out.leftAsked = p.asked.splice(0);
  }

  // -- Discovery off: no MusicBrainz chip, scope or buttons
  {
    const p = page();
    const screen = p.document.createElement('div');
    screen.innerHTML = `
      <div id="discoveryScopeRow"><button class="f-chip" data-value="names"></button>
        <button class="f-chip is-active" id="discoveryMbChip" data-value="mb"></button></div>
      <button id="dEmptyMbBtn"></button><button id="dMbNetBtn"></button>`;
    screen._filters = { scope: 'mb' };
    p.api.applyMbOffered(screen, false);
    const q = s => screen.querySelector(s);
    out.mbOff = { chip: q('#discoveryMbChip').hidden, chipActive: q('#discoveryMbChip').classList.contains('is-active'),
                  names: q('[data-value="names"]').classList.contains('is-active'), scope: screen._filters.scope,
                  scopeUi: screen.dataset.scopeUi, empty: q('#dEmptyMbBtn').hidden, net: q('#dMbNetBtn').hidden };
    p.api.applyMbOffered(screen, true);
    out.mbOn = { chip: q('#discoveryMbChip').hidden, scope: screen._filters.scope };
  }

  process.stdout.write(JSON.stringify(out));
})().catch(e => { console.error(e); process.exit(1); });
"""


@pytest.fixture(scope="module")
def out() -> dict:
    proc = subprocess.run([NODE, "-e", DRIVER, str(PAGE)], input=json.dumps({"code": CODE}),
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


ORDER = ["Home", "Now Playing", "Artist page", "Album page", "Genre page", "Discovery", "Radio", "Assistant"]
ROWS = ["favourite_artists", "recommendations", "similar_tracks", "similar_artists", "missing_albums",
        "popular_tracks", "similar_albums", "genre_artists", "discovery", "radio", "assistant"]


def test_the_places_stand_by_screen_in_the_order_of_use_under_discover_new_and_the_librarys_figures(out):
    """His order (2026-12-13): the Library's figures lifted alone under
    Discover new; the line that says what a place's switch does just above
    the first heading; what enrichment reached and the footprint after."""
    assert out["order"] == ["Library", *ORDER, "Enrichment", "Footprint"]
    assert [r["place"] for r in out["onRows"]] == ROWS
    assert 0 <= out["masterAt"] < out["libraryAt"] < out["lineAt"] < out["homeAt"] < out["firstPlaceAt"]
    assert out["radioLabel"]
    by = {r["place"]: r for r in out["onRows"]}
    assert by["similar_albums"] == {"place": "similar_albums", "on": False, "disabled": False, "want": ""}
    assert all(r["on"] and not r["disabled"] and r["want"] == "1" for p, r in by.items() if p != "similar_albums")
    assert out["onLine"].startswith("Off in a place: it lists your own music")


def test_discover_new_off_shows_every_place_off_and_disabled_and_keeps_each_wish(out):
    assert all(not r["on"] and r["disabled"] for r in out["offRows"])
    assert {r["place"]: r["want"] for r in out["offRows"]}["assistant"] == ""
    assert {r["want"] for r in out["offRows"] if r["place"] != "assistant"} == {"1"}
    assert out["offLine"].startswith("Discover new is off: only your library shows")


def test_a_tap_writes_its_own_place_and_discover_new_repaints_the_places_in_place(out):
    assert out["tapPuts"] == [{"places": {"similar_artists": False}}, {"places": {"popular_tracks": True}},
                              {"radio_streamed": False}]
    assert out["afterTaps"] == [
        {"place": "similar_artists", "on": False, "disabled": False, "want": ""},
        {"place": "popular_tracks", "on": True, "disabled": False, "want": "1"},
        {"place": "radio", "on": False, "disabled": False, "want": ""},
    ]
    assert out["masterPut"] == [{"enabled": False}]
    assert all(not r["on"] and r["disabled"] for r in out["masterOff"])
    assert out["masterOffLine"].startswith("Discover new is off")
    # on again: each place as its own wish left it
    assert {r["place"]: r["on"] for r in out["masterOn"]} == {
        p: p not in ("similar_artists", "radio") for p in ROWS}
    assert out["sameBlock"]


def test_the_nodes_word_paints_the_switches_in_place_and_a_write_in_flight_keeps_its_intent(out):
    assert out["said"] == [
        {"place": "genre_artists", "on": False, "disabled": False, "want": ""},
        {"place": "discovery", "on": True, "disabled": False, "want": "1"},     # its own write in flight
        {"place": "radio", "on": False, "disabled": False, "want": ""},
        {"place": "assistant", "on": True, "disabled": False, "want": "1"},
    ]
    assert out["saidOff"] == {"master": False, "rows": True}


def test_a_page_asks_again_only_for_a_place_that_moved_and_redraws_only_a_new_answer(out):
    assert out["firstAsked"] == [] and out["otherAsked"] == []
    assert out["movedAsked"] == ["/api/artists/a"]
    assert out["allAsked"] == ["/api/artists/a", "/api/genres/g"]
    assert out["drawn"] == [["artist", "A1"]]          # the genre's answer was the same: no redraw
    assert out["leftAsked"] == ["/api/artists/a"]      # a page left is asked nothing


def test_discovery_off_offers_no_musicbrainz(out):
    assert out["mbOff"] == {"chip": True, "chipActive": False, "names": True, "scope": "names",
                            "scopeUi": "names", "empty": True, "net": True}
    assert out["mbOn"] == {"chip": False, "scope": "names"}


def test_every_shelf_drawn_follows_its_switch_and_a_new_answer_is_drawn_as_it_came():
    """An owned album's page draws its Similar albums again from the memo at
    every repaint (a variant picked, what opens here moved): the slot follows
    the switch where it is drawn, never only where it was fetched, so the
    memo never keeps neighbours the switch took away. A phantom album whose
    first answer is empty follows too. The artist and the genre page draw a
    follower's answer as it came: one task, no blank frame, no second ask."""
    album = _function("renderAlbum")
    fill = album[album.index("const fillSimilar = (slot) => {"):]
    assert fill.index("followPlaces(slot, ['similar_albums'], similarUrl, similarText, t => {") \
        < fill.index("slot.hidden = true")
    assert album.count("followPlaces(") == 1
    phantom = _function("loadPhantomSimilar")
    empty = phantom.index("if (!(JSON.parse(text).results || []).length) {")
    assert "if (!slot._places) followPlaces(slot, ['similar_albums'], url, text, draw);" in phantom[empty:]
    for head, again in (("renderArtist", "const again = t => renderArtist(root, artistId, selectedMbid, t);"),
                        ("renderGenre", "t => renderGenre(root, genreId, t)")):
        page = _function(head)
        assert again in page and "let text = said;\n      if (text === null) {" in page, head
