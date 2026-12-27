"""What waits for the AI models keeps its place (TILE-PENDING-1, B-556; the
owner's smoke of 0.3.17: More opened with eight tiles, and "Offline databases"
came minutes later as the third and moved the rest). A launcher opens while
its model stack still installs, so for its first minutes a full node read as a
Nano one. app-shell.js's own code — the More drawer, the hardware answer the
page holds, the look and its tap, Discovery with its filters — runs as written
on tests/dom_page.js:

- More has its nine tiles, in one order and ordinary, whatever becomes of the
  models: while the stage runs, as it lands or fails with the drawer open, on
  a strong machine with no models at all. "Offline databases" follows its own
  answer — the machine's (the owner, 2026-12-22) — and a machine too small for
  them has its tile dimmed from the start, and the page behind it says why.
- Discovery's three AI scopes stand in their places while the models are on
  their way, dimmed and breathing (`is-pending`, `aria-disabled`); a tap says
  the stage's own line and picks nothing; they turn ordinary where they stand
  at the landing's word, with no redraw, and go where the install failed.
- An answer that arrives after a later one asked for paints nothing; the
  stage's bytes ask nothing of the node.
- The look: opacity alone, a label readable at its dimmest, no motion where
  the person asked for none.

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
CSS = re.sub(r"/\*.*?\*/", "", (STATIC / "style.css").read_text(encoding="utf-8"), flags=re.S)
TOKENS = (STATIC / "tokens.css").read_text(encoding="utf-8")


def _between(start: str, end: str) -> str:
    at = SHELL.index(start)
    return SHELL[at:SHELL.index(end, at)]


def _object(name: str) -> str:
    start = SHELL.index(f"\n  const {name} = {{\n") + 1
    return SHELL[start:SHELL.index("\n  };\n", start) + len("\n  };")]


def _function(head: str) -> str:
    at = SHELL.find(f"\n  function {head}(")
    start = (at if at >= 0 else SHELL.index(f"\n  async function {head}(")) + 1
    return SHELL[start:SHELL.index("\n  }\n", start) + len("\n  }")]


ANALYSE = re.search(r'<button class="btn btn-secondary" data-action="enrich"[^>]*>Analyse library</button>', SHELL).group(0)

DRIVER = r"""
'use strict';
const vm = require('node:vm');
const { Window } = require(process.argv[process.argv.length - 1]);
const { code, analyse } = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));

const GB = 1024 ** 3;
const stage = (phase, more = {}) => ({ phase, tier: 'full', download_bytes: 8 * GB, ...more });
const HW = {
  running: { nano: true, models: 'absent', models_switch: true, models_coming: true,
             restart_required: false, detected: { ml_available: false },
             models_stage: stage('downloading', { done: 1 * GB, total: 3 * GB }) },
  begun: { nano: true, models: 'absent', models_switch: true, models_coming: true,
           restart_required: false, detected: { ml_available: false }, models_stage: { phase: 'idle', tier: null } },
  taking: { nano: true, models: 'off', models_switch: true, models_coming: true, restart_required: true,
            detected: { ml_available: false }, models_stage: stage('idle') },
  nextStart: { nano: true, models: 'absent', models_switch: true, models_coming: true,
               restart_required: true, detected: { ml_available: false },
               models_stage: stage('done', { attached: false }) },
  landed: { nano: false, models: 'on', models_switch: true, models_coming: false,
            restart_required: false, detected: { ml_available: true }, models_stage: stage('done', { attached: true }) },
  failed: { nano: true, models: 'absent', models_switch: true, models_coming: false,
            restart_required: false, detected: { ml_available: false },
            models_stage: stage('failed', { failure: { kind: 'download', detail: 'reset' } }) },
  nano: { nano: true, models: 'absent', models_switch: true, models_coming: false,
          restart_required: false, detected: { ml_available: false }, models_stage: null },
};

// The node: what it answers now, how often it was asked, and answers held back to arrive late
function page(first) {
  const win = new Window({ innerWidth: 360, innerHeight: 800 });
  const document = win.document;
  document.body.innerHTML = '<nav class="bottom-nav"><button class="nav-tab" data-route="more"></button></nav><div id="app"></div>';
  const node = { state: first, databases: { offered: true, obstacle: null }, asked: 0, late: null, down: false };
  const navigated = [], toasts = [];
  const ctx = {
    window: win, document, console, setTimeout, clearTimeout, URLSearchParams,
    escapeHtml: s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;'),
    escapeProfileHtml: s => String(s),
    siteLink: p => 'https://sautium.net' + p, SITE_PATHS: { home: '/' },
    navigate: h => navigated.push(h), currentRoute: 'home', updateFabVisibility() {}, updateNavActive() {},
    parseHash: () => 'discovery',
    hqpHere: { hear() {}, read() {} }, hqpHereState: () => null, supplyWeak: () => false,
    notices: { list: () => [], get: () => null, toast: t => toasts.push(t) },
    guide: { paint() {} }, sheetDrag: () => ({ rest() {} }),
    photoPlaces: () => [], fillPhoto() {}, photoAway() {}, _photoSaid: new Map(), _browserZone: () => null,
    PROFILE_DISPLAY_NAMES: { full: 'Curator' },
    // Discovery's neighbours: its search, its other filters, its shelf
    fetchShuffle: async () => {}, wireDiscoverySearch() {}, triggerDiscoverySearch() {}, followPlaces() {},
    wireGenreFilter() {}, wireArtistFilter() {}, wireInstrumentSuggest() {}, wireSeedFilter() {},
    updateSearchScopeUi() {},
    fetch: async url => {
      if (url === '/api/settings/hardware') {
        node.asked++;
        const answer = JSON.parse(JSON.stringify(HW[node.state]));
        if (node.late) await node.late;
        if (node.down) return { ok: false, status: 503, json: async () => ({}) };
        return { ok: true, json: async () => answer };
      }
      if (url === '/api/settings/databases') return { ok: true, json: async () => node.databases };
      if (url === '/api/discovery/mb-status') return { ok: true, text: async () => JSON.stringify({ available: true, state: 'local', offered: true }) };
      return { ok: false, status: 503, json: async () => ({}), text: async () => '' };
    },
  };
  vm.createContext(ctx);
  vm.runInContext(code + '\nthis.__more = moreDrawer; this.__wake = libraryWake; this.__discovery = renderDiscovery;'
    + ' this.__mbChip = applyMbChipState; this.__ask = nodeHardware; this.__held = () => _hardware;', ctx);
  return { document, node, navigated, toasts, more: ctx.__more, discovery: ctx.__discovery, mbChip: ctx.__mbChip,
           ask: ctx.__ask, held: ctx.__held, hear: (event, data) => ctx.__wake._heard({ event, data }),
           root: document.getElementById('app') };
}
const settled = () => new Promise(r => setImmediate(() => setImmediate(() => setImmediate(r))));
const tiles = p => p.document.querySelectorAll('.more-tile').filter(t => !t.hidden)
  .map(t => t.querySelector('.more-tile-label').textContent);
const pendingTiles = p => p.document.querySelectorAll('.more-tile.is-pending').length;

const chips = p => Object.fromEntries(p.document.querySelectorAll('#discoveryScopeRow .f-chip').map(c =>
  [c.getAttribute('data-value'), c.hidden ? 'hidden' : [c.classList.contains('is-pending') ? 'pending' : 'ordinary',
    c.getAttribute('aria-disabled'), c.classList.contains('is-active')].join(' ')]));
const chip = (p, v) => p.document.querySelector(`#discoveryScopeRow .f-chip[data-value="${v}"]`);

(async () => {
  const out = {};

  // -- the drawer: the stage runs, then lands, with it open
  {
    const p = page('running');
    p.more.init();                       // the page's start: the first answer asked
    p.more.open();
    const seen = [tiles(p)];
    await settled(); seen.push(tiles(p));
    p.hear('models_stage', stage('downloading', { done: 2 * GB, total: 3 * GB })); await settled(); seen.push(tiles(p));
    p.hear('models_stage', stage('checking')); await settled(); seen.push(tiles(p));
    p.node.state = 'landed';
    p.hear('models_stage', stage('done', { attached: true })); await settled(); seen.push(tiles(p));
    p.more.close(); p.more.open(); await settled(); seen.push(tiles(p));
    p.document.querySelector('[data-go="more/databases"]').click();
    out.running = { seen, pending: pendingTiles(p), navigated: p.navigated };
  }
  // -- it fails with the drawer open, and at the next open
  {
    const p = page('running');
    p.more.init(); await settled();
    p.more.open(); await settled();
    p.node.state = 'failed';
    p.hear('models_stage', HW.failed.models_stage); await settled();
    out.failed = [tiles(p)];
    p.more.close(); p.more.open(); await settled();
    out.failed.push(tiles(p));
  }
  // -- no models at all: a strong machine, then one too small for the databases
  for (const [name, databases] of [['strong', { offered: true, obstacle: null }],
                                   ['small', { offered: false, obstacle: { kind: 'memory', ram_gb: 3.8 } }]]) {
    const p = page('nano');
    p.node.databases = databases;
    p.more.init(); await settled();              // the page's first answers, before a tap on More
    p.more.open();
    out[name] = [tiles(p)];
    await settled(); out[name].push(tiles(p));
    p.document.querySelector('[data-go="more/databases"]').click();
    out[name + ' tap'] = [p.document.querySelectorAll('.more-tile.is-not-here')
      .map(t => t.querySelector('.more-tile-label').textContent), p.navigated];
  }

  // -- Discovery's scopes through the stage
  {
    const p = page('running');
    await p.discovery(p.root); await settled();
    const s = {}; out.scopes = s;
    s.running = chips(p);
    const drawn = chip(p, 'sound'), screen = p.document.querySelector('.discovery-screen');
    drawn.click();
    s.tap = { chips: chips(p), scope: screen._filters.scope, toast: p.toasts.map(t => [t.kind, t.key, t.title, t.text, t.action.label]) };
    p.toasts[0].action.run();
    s.action = p.navigated;
    // the bytes move the words of a tap and ask the node nothing
    const asked = p.node.asked;
    p.hear('models_stage', stage('downloading', { done: 2 * GB, total: 3 * GB })); await settled();
    p.hear('models_stage', stage('downloading', { done: 2.5 * GB, total: 3 * GB })); await settled();
    chip(p, 'bio').click();
    s.bytes = { first: p.node.asked - asked, line: p.toasts[1].text };
    p.hear('models_stage', stage('downloading', { done: 2.6 * GB, total: 3 * GB })); await settled();
    s.bytes.next = p.node.asked - asked;
    p.node.state = 'landed';
    p.hear('models_stage', stage('done', { attached: true })); await settled();
    s.landed = chips(p);
    s.same = chip(p, 'sound') === drawn;         // where it stands: no redraw
    chip(p, 'sound').click();
    s.picked = { chips: chips(p), scope: screen._filters.scope, toasts: p.toasts.map(t => [t.kind, t.key]) };
  }
  {
    const p = page('running');
    await p.discovery(p.root); await settled();
    p.node.state = 'failed';
    p.hear('models_stage', HW.failed.models_stage); await settled();
    out.scopes.failed = chips(p);
  }
  // -- it fails, the node starts again under the open page, and fails again before another phase's word
  {
    const p = page('running');
    await p.discovery(p.root); await settled();
    const again = out.scopes.again = [];
    for (let run = 0; run < 2; run++) {
      p.node.state = 'begun';
      p.hear('stream', { id: 'c' + run }); await settled(); again.push(chips(p).sound);
      p.node.state = 'failed';
      p.hear('models_stage', HW.failed.models_stage); await settled(); again.push(chips(p).sound);
    }
  }
  // -- the switch turned on over a stack the process holds: taken now, not at the next start
  {
    const p = page('taking');
    await p.discovery(p.root); await settled();
    chip(p, 'bio').click();
    out.scopes['says taking'] = p.toasts[0].text;
  }
  // -- Library's Analyse, as its screen writes it: the tap waits, the landing gives it back
  {
    const p = page('running');
    p.root.innerHTML = analyse;
    const button = p.document.querySelector('[data-action="enrich"]'), ran = [];
    button.addEventListener('click', () => ran.push(1));
    await p.ask(); await settled();
    const look = () => [button.hidden, button.classList.contains('is-pending'), button.getAttribute('aria-disabled')];
    out.analyse = { running: look() };
    button.click();
    out.analyse.tap = [ran.length, p.toasts.length];
    p.node.state = 'landed';
    p.hear('models_stage', stage('done', { attached: true })); await settled();
    out.analyse.landed = look();
    button.click();
    out.analyse.ran = [ran.length, p.toasts.filter(t => t.kind === 'info').length];
  }
  // -- the first ask of all fails: the connection's asks again
  {
    const p = page('running');
    p.node.down = true;
    await p.discovery(p.root); await settled();
    const s = [chips(p).sound];
    p.node.down = false;
    p.hear('stream', { id: 'c1' }); await settled(); s.push(chips(p).sound);
    out.scopes.down = s;
  }
  for (const state of ['nano', 'landed', 'begun', 'nextStart']) {
    const p = page(state);
    await p.discovery(p.root); await settled();
    out.scopes['opened ' + state] = chips(p);
    if (state === 'begun' || state === 'nextStart') {
      chip(p, 'lyrics').click();
      out.scopes['says ' + state] = p.toasts[0].text;
    }
  }

  // -- the MusicBrainz probe wears the same look, and nothing else of it
  {
    const p = page('landed');
    await p.discovery(p.root); await settled();
    const mb = chip(p, 'mb'), say = () => [mb.classList.contains('is-pending'), mb.classList.contains('is-disabled'), mb.getAttribute('aria-disabled')];
    out.mb = {};
    for (const s of [{ available: false, state: 'searching' }, { available: false, state: 'none' }, { available: true, state: 'remote' }]) {
      p.mbChip(mb, s); out.mb[s.state] = say();
    }
  }

  // -- a slow first answer never paints over a later one; a new connection asks again
  {
    const p = page('running');
    let release; p.node.late = new Promise(r => { release = r; });
    const slow = p.ask();
    await settled();
    p.node.late = null; p.node.state = 'landed';
    p.hear('models_stage', stage('done', { attached: true })); await settled();
    const held = p.held().models_coming;
    release(); await slow; await settled();
    const after = p.held().models_coming;
    const asked = p.node.asked;
    p.hear('stream', { id: 'c2' }); await settled();
    out.order = { held, after, reconnect: p.node.asked - asked };
  }
  process.stdout.write(JSON.stringify(out));
})().catch(e => { console.error(e); process.exit(1); });
"""


@pytest.fixture(scope="module")
def run():
    if NODE is None:
        pytest.skip("node not installed")
    code = "\n".join([
        _object("libraryWake"),
        "  const _freshSeq = new Map();", _function("claimFresh"),
        _function("_fetchDumps"),
        _between("  // Why this machine is not offered the databases", "  async function renderDatabases(root)"),
        _between("  // The stack on its way in is taken by this run once it lands", '  // The "AI models" row: the owner'),
        _object("moreDrawer"),
        _between("  const SVG_SEARCH = ", "  // Placeholder + badge follow the search scope"),
        "  let _discoveryScreen = null;",
        _between("  async function renderDiscovery(root) {", "  // A query that reached an AI scope"),
        _function("mbScopeWords"), _function("applyMbChipState"), _function("applyMbOffered"),
        _function("wireDiscoveryFilters"),
    ])
    result = subprocess.run([NODE, "-e", DRIVER, str(REPO_ROOT / "tests" / "dom_page.js")],
                            input=json.dumps({"code": code, "analyse": ANALYSE}), capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


NINE = ["Library", "Beyond your library", "Offline databases", "Profile", "My gear", "AI assistant", "Network",
        "This machine", "Support"]


def test_more_has_its_nine_tiles_whatever_becomes_of_the_models(run):
    """The owner's case: every tile in its place at the first open of a
    launcher whose models still install, through each word of the stage, at
    its landing with the drawer open, and after; where the stage failed; on a
    strong machine that runs none. No tile needs a model, so none is ever
    pending."""
    assert run["running"]["seen"] == [NINE] * 6
    assert run["running"]["pending"] == 0 and run["running"]["navigated"] == ["more/databases"]
    assert run["failed"] == [NINE] * 2 and run["strong"] == [NINE] * 2


def test_a_machine_too_small_for_the_databases_has_their_tile_dimmed_and_its_page_says_why(run):
    """Hidden, it left an empty cell and no word (the owner in a Sandbox of
    4 GB, 2026-12-27)."""
    assert run["small"] == [NINE] * 2
    assert run["small tap"] == [["Offline databases"], ["more/databases"]]
    assert run["strong tap"] == [[], ["more/databases"]]


ORDINARY, PENDING = "ordinary  false", "pending true false"


def test_the_ai_scopes_stand_pending_while_the_models_are_on_their_way(run):
    s = run["scopes"]
    assert s["running"] == {"names": "ordinary  true", "bio": PENDING, "sound": PENDING, "lyrics": PENDING, "mb": ORDINARY}
    # from the first moment, before the stage's first word; and for a stack taken at the next start
    assert s["opened begun"] == s["opened nextStart"] == s["running"]
    assert s["opened landed"] == {**{k: ORDINARY for k in ("bio", "sound", "lyrics", "mb")}, "names": "ordinary  true"}
    assert s["opened nano"] == {"names": "ordinary  true", "bio": "hidden", "sound": "hidden", "lyrics": "hidden",
                                "mb": ORDINARY}


def test_a_tap_on_a_pending_scope_says_why_and_picks_nothing(run):
    """Never a dead button: the stage's own line, as This machine says it,
    with the way there; the scope stays."""
    s = run["scopes"]
    assert s["tap"] == {"chips": s["running"], "scope": "names", "toast": [[
        "info", "models.stage", "AI models",
        "Installing — 1.0 of 3.0 GB. The library, the player and HQPlayer work now; search by sound and analysis "
        "start when the models land.", "This machine"]]}
    assert s["action"] == ["more/machine"]
    # the words follow the stage's bytes, which ask the node nothing: the first word a page hears is its one read
    assert s["bytes"]["line"].startswith("Installing — 2.5 of 3.0 GB.")
    assert s["bytes"]["first"] == s["bytes"]["next"] == 1
    assert s["says begun"] == "Installing."
    assert s["says nextStart"] == "On from the next start of Sautium."
    assert s["says taking"] == "Installing."


def test_a_landing_turns_the_scopes_ordinary_where_they_stand_and_a_failure_ends_the_look(run):
    s = run["scopes"]
    assert s["landed"] == s["opened landed"] and s["same"] is True
    assert s["picked"] == {"chips": {**s["landed"], "names": ORDINARY, "sound": "ordinary  true"}, "scope": "sound",
                           # the landing's own news takes the place of a "why" still on screen; the pick says nothing
                           "toasts": [["info", "models.stage"], ["info", "models.stage"], ["success", "models.stage"]]}
    assert s["failed"] == s["opened nano"]


def test_a_failure_after_a_restart_ends_the_look_as_the_first_did(run):
    """The page outlives the node's runs: the second run's failure is the same
    word as the last one heard, and is news all the same."""
    assert run["scopes"]["again"] == [PENDING, "hidden"] * 2
    # and a page whose first ask failed learns what the node is at its connection
    assert run["scopes"]["down"] == [ORDINARY, PENDING]


def test_librarys_analyse_waits_and_works_where_it_stands(run):
    a = run["analyse"]
    assert a["running"] == [False, True, "true"] and a["tap"] == [0, 1]
    assert a["landed"] == [False, False, None] and a["ran"] == [1, 1]


def test_the_musicbrainz_probe_wears_the_same_look(run):
    assert run["mb"] == {"searching": [True, False, "true"], "none": [False, True, None], "remote": [False, False, None]}


def test_the_answer_held_is_the_newest_asked_for_and_a_new_connection_asks_again(run):
    assert run["order"] == {"held": False, "after": False, "reconnect": 1}


# -- the look -------------------------------------------------------------------------------------

def _token(name: str) -> tuple:
    value = re.search(rf"--color-{name}:\s*#([0-9A-Fa-f]{{6}})", TOKENS).group(1)
    return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))


def _contrast(a: tuple, b: tuple) -> float:
    def luminance(c):
        r, g, b = (v / 255 / 12.92 if v / 255 <= 0.03928 else ((v / 255 + 0.055) / 1.055) ** 2.4 for v in c)
        return 0.2126 * r + 0.7152 * g + 0.0722 * b
    hi, lo = sorted((luminance(a), luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_the_look_is_opacity_alone_slow_and_readable_at_its_dimmest():
    """One class, a breath of three seconds and more, no colour of its own; at
    its dimmest a chip's label (text on the surface) and the button's (text on
    the page) keep 4.5:1, the element's own ground fading with it; with
    reduced motion it is dimmed and still."""
    rule = re.search(r"\n\.is-pending \{([^}]*)\}", CSS).group(1)
    assert rule.strip() == "animation: pending-breath 1.8s ease-in-out infinite alternate;"
    frames = re.search(r"@keyframes pending-breath \{(.*?\})\s*\}", CSS, re.S).group(1)
    assert set(re.findall(r"([\w-]+):", frames)) == {"opacity"}
    still = re.search(r"@media \(prefers-reduced-motion: reduce\) \{\s*\.is-pending \{([^}]*)\}", CSS).group(1)
    assert "animation: none" in still
    dimmest = min(float(v) for v in re.findall(r"opacity: ([\d.]+)", frames + still))
    page, text = _token("foundation"), _token("text")

    def seen(colour):
        return tuple(dimmest * c + (1 - dimmest) * p for c, p in zip(colour, page))
    for ground in (_token("surface"), page):
        assert _contrast(seen(text), seen(ground)) >= 4.5
    # the probe's own pulse is gone: one look for "unavailable for now"
    assert "mb-chip-pulse" not in CSS and "is-searching" not in CSS and "is-searching" not in SHELL
