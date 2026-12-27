"""A search that failed says so on Discovery (SEARCH-WORDS-1), run under Node
on a page that runs app-shell's runUnifiedSearch as written
(tests/dom_page.js): no list answered — the sentence that it did not answer,
never "No matches.", and no offer of the MusicBrainz catalogue, which is for a
miss; some did — what they found, and that a part is missing; all did and
found nothing — "No matches." and the offer. Skipped where Node is not."""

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
    start = SHELL.index(f"\n  function {head}(") + 1
    return SHELL[start:SHELL.index("\n  }\n", start) + len("\n  }")]


CODE = "\n".join([
    _between("  const DISCOVERY_BLOCKS = [", "  // Filter rows for the advanced panel."),
    _between("  const DISCOVERY_SEARCH_URL", "\n"),
    _function("unansweredWords"), _function("clearDiscoveryBlock"), _function("runUnifiedSearch"),
])

DRIVER = r"""
'use strict';
const vm = require('node:vm');
const { Window } = require(process.argv[process.argv.length - 1]);
const code = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));

async function search(answers, clocks = null, { scope = 'names', sound = '' } = {}) {
  const win = new Window({ innerWidth: 360, innerHeight: 800 });
  win.Sautium = { auth: { clocksApart: () => clocks } };
  const ctx = {
    window: win, document: win.document, Promise, String, URLSearchParams, Object, Set,
    console: { warn() {} }, DISCOVERY_FETCH_WINDOW: 30,
    DISCOVERY_MODEL_LOADING: 'loading', discoveryNoModels: () => 'no models',
    sayDiscoveryModels() {}, appendFilterParams() {}, rerunWarmedDiscovery() {},
    renderDiscoveryBlock: (screen, b, data) => {
      screen.querySelector('#dBlock-' + b.id).hidden = !data.results.length;
    },
    fetch: async url => {
      const a = answers[new URLSearchParams(url.split('?')[1]).get('target')];
      if (a === 'silent') throw new Error('The node is not answering right now. Try again.');
      return typeof a === 'number' ? { ok: false, status: a } : { ok: true, json: async () => ({ results: a }) };
    },
  };
  vm.createContext(ctx);
  vm.runInContext(code + '\nthis.__run = runUnifiedSearch;', ctx);
  const screen = win.document.createElement('div');
  screen.innerHTML = `<div id="discoveryShuffle"></div><button id="discoveryMbChip"></button>
    <div id="discoveryScopeRow"><span data-value="sound" ${sound}></span></div>
    <section id="discoveryResults"><div id="dSearching"></div>
      ${['artists', 'albums', 'tracks', 'genres'].map(b => `<div id="dBlock-${b}"><div class="discovery-section-head"><h3></h3></div><div id="dBody-${b}"></div></div>`).join('')}
      <div id="dEmpty" hidden><p></p><button id="dEmptyMbBtn" hidden></button><button id="dEmptySoundBtn"></button></div></section>`;
  screen._filters = { scope };
  ctx.__run(screen, 'moon', 1, () => 1);
  await new Promise(r => setTimeout(r, 20));
  const q = s => screen.querySelector(s);
  return { said: q('#dEmpty').hidden ? null : q('#dEmpty p').textContent, offer: !q('#dEmptyMbBtn').hidden, sound: !q('#dEmptySoundBtn').hidden,
           searching: !q('#dSearching').hidden, tracks: !q('#dBlock-tracks').hidden };
}

(async () => {
  const all = a => ({ artist: a, album: a, track: a, genre: a });
  process.stdout.write(JSON.stringify({
    silent: await search(all('silent')),
    error: await search(all(500)),
    clocks: await search(all('silent'), 'The clocks are apart.'),
    oneMissing: await search({ ...all([]), album: 500 }),
    part: await search({ ...all([{}]), album: 'silent' }),
    none: await search(all([])),
    found: await search(all([{}])),
    noModels: await search(all([]), null, { sound: 'hidden' }),
    modelsComing: await search(all([]), null, { sound: 'class="is-pending"' }),
    bySound: await search(all([]), null, { scope: 'sound' }),
  }));
})();
"""


@pytest.fixture(scope="module")
def said() -> dict:
    proc = subprocess.run([NODE, "-e", DRIVER, str(PAGE)], input=json.dumps(CODE),
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


FAILED = "The search did not answer. Search again to retry."


@pytest.mark.parametrize("case", ["silent", "error", "oneMissing"])
def test_a_search_that_failed_is_no_miss(said, case):
    """One list that did not answer beside three empty ones too: what it holds
    is not known."""
    assert said[case] == {"said": FAILED, "offer": False, "sound": False, "searching": False, "tracks": False}


def test_what_the_other_lists_found_stays_with_word_of_the_missing_one(said):
    assert said["part"] == {"said": "Part of the search did not answer. Search again to retry.",
                            "offer": False, "sound": False, "searching": False, "tracks": True}


def test_a_node_refusing_over_the_clocks_says_that(said):
    assert said["clocks"]["said"] == "The clocks are apart."


def test_a_miss_and_a_find_are_as_they_were(said):
    assert said["none"] == {"said": "No matches.", "offer": True, "sound": True, "searching": False, "tracks": False}
    assert said["found"] == {"said": None, "offer": False, "sound": False, "searching": False, "tracks": True}


def test_a_miss_offers_the_search_by_sound_where_it_can_be_done(said):
    """A description typed into the names' search found nothing, with no word
    that "Sound · AI" sits under Advanced filters (B-703). Offered from the
    names alone, and where the models are on this node."""
    assert [said[case]["sound"] for case in ("none", "noModels", "modelsComing", "bySound")] == [True, False, False, False]
    assert {said[case]["said"] for case in ("noModels", "modelsComing", "bySound")} == {"No matches."}


MB_CODE = "\n".join([
    _between("  const DISCOVERY_BLOCKS = [", "  // Filter rows for the advanced panel."),
    _between("  const DISCOVERY_SCOPE_UI = {", "  /* ---------- Discovery's search session"),
    _function("applyMbChipState"), _function("clearDiscoveryBlock"), _function("runUnifiedSearch"),
    _function("runMbSearch"),
])

MB_DRIVER = r"""
'use strict';
const vm = require('node:vm');
const { Window } = require(process.argv[process.argv.length - 1]);
const code = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));

async function page(state) {
  const win = new Window({ innerWidth: 360, innerHeight: 800 });
  const ctx = {
    window: win, document: win.document, Promise, String, URLSearchParams, Object, Set, console: { warn() {} },
    sayDiscoveryModels() {}, setPending() {}, dumpsOffered: () => true, mbCooldownWords: () => 'cooldown',
    renderMbArtistRow: () => '', renderMbAlbumRow: () => '',
    renderMbBlock: (screen, id, title, html, count) => { screen.querySelector('#dBlock-' + id).hidden = !count; },
    fetch: async () => ({ ok: true, json: async () => ({ available: true, remote: state === 'remote', artists: [], albums: [] }) }),
  };
  vm.createContext(ctx);
  vm.runInContext(code + '\nthis.__run = runUnifiedSearch; this.__chip = applyMbChipState; this.__scope = updateSearchScopeUi;', ctx);
  const screen = win.document.createElement('div');
  screen.className = 'discovery-screen';
  screen.innerHTML = `<input id="discoverySearchInput"><div id="discoveryShuffle"></div>
    <button id="discoveryMbChip"></button><p id="discoveryMbNote" hidden></p>
    <section id="discoveryResults"><div id="dSearching"></div>
      ${['artists', 'albums', 'tracks', 'genres'].map(b => `<div id="dBlock-${b}"><div class="discovery-section-head"><h3></h3></div><div id="dBody-${b}"></div></div>`).join('')}
      <div id="dEmpty" hidden><p></p><button id="dEmptyMbBtn" hidden></button><button id="dEmptySoundBtn"></button><button id="dMbNetBtn" hidden></button></div></section>`;
  win.document.body.appendChild(screen);
  screen._filters = { scope: 'mb' };
  const q = s => screen.querySelector(s);
  ctx.__scope(screen);
  const words = () => ({ field: q('#discoverySearchInput').placeholder, note: q('#discoveryMbNote').textContent,
                         offer: q('#dEmptyMbBtn').textContent, shown: !q('#discoveryMbNote').hidden });
  const said = async explicit => {
    ctx.__run(screen, 'moon', 1, () => 1, explicit);
    await new Promise(r => setTimeout(r, 20));
    return q('#dEmpty p').textContent;
  };
  ctx.__chip(q('#discoveryMbChip'), { state, available: true });
  const out = { ...words(), typing: await said(false), none: await said(true) };
  // the offline database lands, or goes, under the open page
  ctx.__chip(q('#discoveryMbChip'), { state: state === 'local' ? 'remote' : 'local', available: true });
  out.after = words().field;
  screen._filters.scope = 'names';
  ctx.__scope(screen);
  out.names = [words().field, words().shown];
  return out;
}
(async () => process.stdout.write(JSON.stringify({ local: await page('local'), network: await page('remote') })))();
"""


def test_a_search_other_nodes_answer_is_said_to_be_for_artists():
    """B-637: with no offline database the network answers for an artist by
    name, and the page promised the whole catalogue. The words follow the
    chip's state, a change of it under the open page too."""
    proc = subprocess.run([NODE, "-e", MB_DRIVER, str(PAGE)], input=json.dumps(MB_CODE),
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    names = ["Artist, album, track, or genre name…", False]
    assert out["network"] == {
        "field": "Artist…", "shown": True, "offer": "Search MusicBrainz for artists",
        "note": "Filters apply to library scopes. Other nodes search MusicBrainz for artists, by name.",
        "typing": "Artist search runs on shared volunteer nodes — press Enter or tap Search when the name is ready.",
        "none": "No artist found by this name on the network.", "after": "Artist or album…", "names": names}
    assert out["local"] == {
        "field": "Artist or album…", "shown": True, "offer": "Search the MusicBrainz catalog",
        "note": "Filters apply to library scopes — MusicBrainz searches the whole catalog by name.",
        "typing": "No matches in MusicBrainz.", "none": "No matches in MusicBrainz.",
        "after": "Artist…", "names": names}


JUMP_CODE = "\n".join([
    _between("  const DISCOVERY_JUMPS = [", "  // Filter rows for the advanced panel."),
    "function wireJumps(screen) {",
    _between("    for (const [jump, chipOf] of DISCOVERY_JUMPS) {\n      screen", "    const mbNet = "),
    "}",
])

JUMP_DRIVER = r"""
'use strict';
const vm = require('node:vm');
const { Window } = require(process.argv[process.argv.length - 1]);
const win = new Window({ innerWidth: 360, innerHeight: 800 });
const pressed = [];
const ctx = { document: win.document, triggerDiscoverySearch: (screen, explicit) => pressed.push(['search', explicit]) };
vm.createContext(ctx);
vm.runInContext(JSON.parse(require('node:fs').readFileSync(0, 'utf8')) + '\nthis.__wire = wireJumps;', ctx);
const screen = win.document.createElement('div');
screen.innerHTML = `<span id="discoveryMbChip"></span><div id="discoveryScopeRow"><span data-value="sound"></span></div>
  <button id="dEmptyMbBtn"></button><button id="dEmptySoundBtn"></button>`;
const q = s => screen.querySelector(s);
q('#discoveryMbChip').addEventListener('click', () => pressed.push('mb'));
q('[data-value="sound"]').addEventListener('click', () => pressed.push('sound'));
ctx.__wire(screen);
q('#dEmptySoundBtn').click();
q('#dEmptyMbBtn').click();
q('[data-value="sound"]').classList.add('is-pending');
q('#dEmptySoundBtn').click();
process.stdout.write(JSON.stringify(pressed));
"""


def test_an_offer_presses_its_scopes_chip_and_searches_again():
    proc = subprocess.run([NODE, "-e", JUMP_DRIVER, str(PAGE)], input=json.dumps(JUMP_CODE),
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == ["sound", ["search", True], "mb", ["search", True]]
