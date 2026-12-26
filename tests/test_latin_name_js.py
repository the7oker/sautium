"""The Latin form beside a name in another script, in the Web UI (LATIN-NAME-1,
B-656), run under Node on a page that runs app-shell's code as written
(tests/dom_page.js): every tile and list of artists shows it in brackets
after the name, each in a `<bdi>` of its own, and an artist with none looks
as he did — no empty pair; on his own page it is a line under the name, with
no brackets. A name and a form with markup in them are text. A suggestion
picked for the filter makes a chip of the name alone. Skipped where Node is
not."""

import json
import re
import shutil
import subprocess

import pytest

from tests.conftest import REPO_ROOT

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")

SHELL = (REPO_ROOT / "backend" / "static" / "app-shell.js").read_text(encoding="utf-8")
PAGE = REPO_ROOT / "tests" / "dom_page.js"


def _function(head: str) -> str:
    start = SHELL.index(f"\n  function {head}(") + 1
    return SHELL[start:SHELL.index("\n  }\n", start) + len("\n  }")]


def _const(head: str, end: str) -> str:
    start = SHELL.index(f"    const {head} = ")
    return SHELL[start:SHELL.index(end, start) + len(end)]


CODE = "\n".join([
    *map(_function, ("hashName", "avatarPlaceholder", "escapeHtml", "artistNameHtml", "pageNameHtml",
                     "renderArtistTile", "renderMbArtistRow", "renderArtistRow", "albumArtistsHtml",
                     "wireSuggestInput", "wireArtistFilter")),
    _const("similarSectionHtml", "\n    };\n"),
    _const("artistTilesHtml", "\n    }).join('');\n"),
])

DRIVER = r"""
'use strict';
const vm = require('node:vm');
const { Window, Ev } = require(process.argv[process.argv.length - 1]);
const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));

const win = new Window({ innerWidth: 360, innerHeight: 800 });
const document = win.document;
let answer = [];
const ctx = {
  window: win, document, console, JSON, Object, String, Math, Promise, URLSearchParams,
  CSS: { escape: s => s }, clearTimeout() {}, setTimeout: fn => fn(),
  artistAvatarInner: (id, initials) => initials, navigateToEntity() {}, enoughToSearch: () => true,
  kinReasonText: () => '',
  fetch: async () => ({ ok: true, json: async () => ({ results: answer }) }),
};
vm.createContext(ctx);
vm.runInContext(input.code + `
  this.__api = { pageNameHtml, renderArtistTile, renderMbArtistRow, renderArtistRow, albumArtistsHtml,
                 similarSectionHtml, artistTilesHtml, wireArtistFilter };`, ctx);
const api = ctx.__api;
const wrap = html => { const d = document.createElement('div'); d.innerHTML = html; return d; };

// every builder of an artist's tile, given the row its route sends
const tiles = {
  home: a => api.renderArtistTile(a),
  musicbrainz: a => wrap(api.renderMbArtistRow([{ ...a, gid: 'g-1' }])),
  search: a => wrap(api.renderArtistRow([{ ...a, artist: a.name, artist_id: a.id }])),
  album: a => wrap(api.albumArtistsHtml([a])),
  similar: a => wrap(api.similarSectionHtml([a])),
  genre: a => wrap(api.artistTilesHtml([a])),
};
const bdis = el => [...el.querySelectorAll('bdi')].map(b => b.textContent);
// what stands for the name: its words as read, what is isolated, the elements a name brought in
const look = el => {
  const name = el.querySelector('.artist-name, .d-artist-name, .similar-name');
  const pair = el.querySelector('.name-pair'), form = el.querySelector('.latin-name');
  return { name: name.textContent, form: form && form.textContent, paired: !!pair,
           bdi: bdis(el), inside: !!pair && name.parentNode === pair && form.parentNode === pair,
           brought: el.querySelectorAll('i, script').length };
};
const page = (name, latin) => {
  const h1 = wrap(`<h1>${api.pageNameHtml(name, latin)}</h1>`).children[0];
  const line = h1.querySelector('.latin-line');
  return { text: h1.textContent, line: line && line.textContent, bdi: bdis(h1),
           brought: h1.querySelectorAll('i').length };
};

(async () => {
  const out = { page: {} };
  for (const [what, [name, latin]] of Object.entries(input.artists)) {
    out[what] = {};
    for (const [t, draw] of Object.entries(tiles)) out[what][t] = look(draw({ id: 'a-1', name, latin }));
    out.page[what] = page(name, latin);
  }
  // the filter's suggestions, and the chip a picked one leaves
  const panel = wrap(`<div id="discoveryArtistChips"></div><input id="discoveryArtistInput">
    <div id="discoveryArtistSuggest"></div>`);
  document.body.appendChild(panel);
  const screen = { _filters: {} }, at = id => panel.querySelector(id);
  answer = Object.values(input.artists).map(([artist, latin], i) => ({ artist_id: 'a-' + i, artist, latin }));
  api.wireArtistFilter(screen, panel);
  at('#discoveryArtistInput').value = 'k';
  at('#discoveryArtistInput').dispatchEvent(new Ev('input', { bubbles: true }));
  await new Promise(r => setTimeout(r, 20));
  const items = [...at('#discoveryArtistSuggest').querySelectorAll('.genre-suggest-item')];
  out.suggested = items.map(i => ({ text: i.textContent.trim().replace(/\s+/g, ' '), bdi: bdis(i),
                                    paired: !!i.querySelector('.name-pair') }));
  items[0].dispatchEvent(new Ev('click', { bubbles: true }));
  out.picked = { chips: [...at('#discoveryArtistChips').children].map(c => c.textContent),
                 artists: screen._filters.artists };
  process.stdout.write(JSON.stringify(out));
})();
"""

ARTISTS = {"other": ("川井憲次", "Kenji Kawai"), "latin": ("<i>Sade</i>", None),
           "markup": ("Ки<i>но</i> & \"Ко\"", "Ki<i>no</i> & 'Co'")}
TILES = ("home", "musicbrainz", "search", "album", "similar", "genre")


@pytest.fixture(scope="module")
def drawn():
    proc = subprocess.run([NODE, "-e", DRIVER, str(PAGE)], input=json.dumps({"code": CODE, "artists": ARTISTS}),
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@pytest.mark.parametrize("tile", TILES)
def test_a_tile_shows_the_form_in_brackets_after_the_name(drawn, tile):
    assert drawn["other"][tile] == {"name": "川井憲次", "form": "(Kenji Kawai)", "paired": True,
                                    "bdi": ["川井憲次", "Kenji Kawai"], "inside": True, "brought": 0}


@pytest.mark.parametrize("tile", TILES)
def test_a_tile_with_no_form_is_the_name_alone(drawn, tile):
    assert drawn["latin"][tile] == {"name": "<i>Sade</i>", "form": None, "paired": False, "bdi": [], "inside": False,
                                    "brought": 0}


@pytest.mark.parametrize("tile", TILES)
def test_a_name_and_a_form_with_markup_in_them_are_text(drawn, tile):
    name, latin = ARTISTS["markup"]
    assert drawn["markup"][tile] == {"name": name, "form": f"({latin})", "paired": True, "bdi": [name, latin],
                                     "inside": True, "brought": 0}


def test_on_his_own_page_the_form_is_a_line_with_no_brackets(drawn):
    name, latin = ARTISTS["markup"]
    assert drawn["page"] == {
        "other": {"text": "川井憲次Kenji Kawai", "line": "Kenji Kawai", "bdi": ["川井憲次", "Kenji Kawai"], "brought": 0},
        "latin": {"text": "<i>Sade</i>", "line": None, "bdi": [], "brought": 0},
        "markup": {"text": name + latin, "line": latin, "bdi": [name, latin], "brought": 0}}
    assert re.findall(r'<h1 class="(?:lean-name|artist-hero-name)">(.*?)</h1>', SHELL) == \
        ["${pageNameHtml(d.name, d.latin)}"] * 2


def test_the_filters_suggestions_show_it_and_a_chip_is_the_name(drawn):
    name, latin = ARTISTS["markup"]
    assert drawn["suggested"] == [
        {"text": "川井憲次 (Kenji Kawai)", "bdi": ["川井憲次", "Kenji Kawai"], "paired": True},
        {"text": "<i>Sade</i>", "bdi": [], "paired": False},
        {"text": f"{name} ({latin})", "bdi": [name, latin], "paired": True}]
    assert drawn["picked"] == {"chips": ["川井憲次"], "artists": ["a-0"]}


def test_no_tile_of_an_artist_builds_his_name_another_way():
    """`artistNameHtml` is the one builder: a name's class stands in no other markup."""
    assert not re.findall(r'class="(?:artist-name|d-artist-name|similar-name)"', SHELL)
    assert set(re.findall(r"artistNameHtml\('([\w-]*)'", SHELL)) == {"artist-name", "d-artist-name", "similar-name", ""}
