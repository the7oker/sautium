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

async function search(answers, clocks = null) {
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
    <section id="discoveryResults"><div id="dSearching"></div>
      ${['artists', 'albums', 'tracks', 'genres'].map(b => `<div id="dBlock-${b}"><div class="discovery-section-head"><h3></h3></div><div id="dBody-${b}"></div></div>`).join('')}
      <div id="dEmpty" hidden><p></p><button id="dEmptyMbBtn" hidden></button></div></section>`;
  screen._filters = { scope: 'names' };
  ctx.__run(screen, 'moon', 1, () => 1);
  await new Promise(r => setTimeout(r, 20));
  const q = s => screen.querySelector(s);
  return { said: q('#dEmpty').hidden ? null : q('#dEmpty p').textContent, offer: !q('#dEmptyMbBtn').hidden,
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
    assert said[case] == {"said": FAILED, "offer": False, "searching": False, "tracks": False}


def test_what_the_other_lists_found_stays_with_word_of_the_missing_one(said):
    assert said["part"] == {"said": "Part of the search did not answer. Search again to retry.",
                            "offer": False, "searching": False, "tracks": True}


def test_a_node_refusing_over_the_clocks_says_that(said):
    assert said["clocks"]["said"] == "The clocks are apart."


def test_a_miss_and_a_find_are_as_they_were(said):
    assert said["none"] == {"said": "No matches.", "offer": True, "searching": False, "tracks": False}
    assert said["found"] == {"said": None, "offer": False, "searching": False, "tracks": True}
