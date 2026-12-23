"""An artist's loose tracks on an album tile, in the Web UI (SINGLES-1 §3.5),
run under Node on a page that runs app-shell's code as written
(tests/dom_page.js): the tile wears the artist's photo, and where the node
has none, the first file's art; where neither loads its title shows, as on
the tile of any album without a cover (B-575). On an artist page's
Albums scroll one dashed gap stands wherever the group changes — his
releases, the ones he is featured on, his loose tracks — and none for a
group that is empty. Skipped where Node is not."""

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


def _line(head: str) -> str:
    start = SHELL.index(head)
    return SHELL[start:SHELL.index("\n", start)]


CODE = "\n".join([
    _line("  const CAA_FRONT = "),
    _line("  const NO_COVER = "),
    _function("artSrc"),
    SHELL[SHELL.index("  const _photoSaid = new Map();"):SHELL.index("  // An album tile's <img>")],
    _function("coverUrl"),
    _function("albumCoverImg"),
    _function("albumTileCover"),
    _function("renderAlbumTile"),
    _function("renderAlbumRow"),
    _function("renderMosaicTile"),
    _function("renderSessionTile"),
    _function("renderMbAlbumRow"),
    _function("albumGroup"),
    _function("groupedAlbumsHtml"),
])

DRIVER = r"""
'use strict';
const vm = require('node:vm');
const { Window, Ev } = require(process.argv[process.argv.length - 1]);
const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));

const win = new Window({ innerWidth: 360, innerHeight: 800 });
const document = win.document;
const ctx = {
  window: win, document, console, JSON, Object, String, Number, Map, encodeURIComponent,
  escapeHtml: s => String(s ?? ''),
  coverPlaceholderColors: () => ({ bg1: '#111', bg2: '#222' }),
  notHereWords: () => ({ mark: 'out' }),
  navigateToEntity() {},
  fetch: async () => ({ ok: true }),
};
vm.createContext(ctx);
vm.runInContext(input.code + `
  this.__api = { renderAlbumTile, renderAlbumRow, renderMosaicTile, renderSessionTile, renderMbAlbumRow, groupedAlbumsHtml };`, ctx);
const api = ctx.__api;

// an <img>'s src reflects its attribute
Object.defineProperty(Object.getPrototypeOf(document.createElement('div')), 'src', {
  get() { return this.getAttribute('src'); }, set(v) { this.setAttribute('src', v); }, configurable: true });
// what the browser does when an image does not load: its onerror attribute
// as written, else an error the page hears on its way down
function fail(img) {
  if (img.getAttribute('onerror')) vm.runInContext('(function () {' + img.getAttribute('onerror') + '})', ctx).call(img);
  else img.dispatchEvent(new Ev('error'));
}
const gone = img => img.hidden || img.style.display === 'none';
function chain(el) {
  document.body.appendChild(el);
  const img = el.querySelector('img');
  const seen = [img.src];
  for (let i = 0; i < 3 && !gone(img); i++) {
    fail(img);
    if (!gone(img)) seen.push(img.src);
  }
  const [, title] = img.parentNode.children;
  return { seen, hidden: img.hidden, title: title.className === 'placeholder-badge' && title.textContent };
}
const wrap = html => { const d = document.createElement('div'); d.innerHTML = html; return d; };

const loose = { id: 'b1', album_id: 'b1', title: 'Other tracks', album: 'Other tracks', artist: 'Aero Chord',
                media_file_id: 7, loose_artist_id: 'a-1' };
const bare = { ...loose, media_file_id: null };
const release = { id: 'r1', album_id: 'r1', title: 'Surface', album: 'Surface', artist: 'Aero Chord',
                  cover_id: 'c-9' };
const out = {};
for (const [name, item] of Object.entries({ loose, bare, release })) {
  out[name] = {
    mosaic: chain(api.renderMosaicTile(item)),
    tile: chain(api.renderAlbumTile(item)),
    row: chain(wrap(api.renderAlbumRow([item]))),
  };
}
// an album with no address of a cover: its square's children, on every shelf
const none = { id: 'n1', album_id: 'n1', title: 'No Sleeve', album: 'No Sleeve', artist: 'A' };
const square = el => [...el.querySelector('.album-cover, .mosaic-cover').children].map(c => [c.className, c.textContent]);
out.none = {
  mosaic: square(api.renderMosaicTile(none)), tile: square(api.renderAlbumTile(none)),
  session: square(api.renderSessionTile(none)), row: square(wrap(api.renderAlbumRow([none]))),
  mb: square(wrap(api.renderMbAlbumRow([none]))),
};
// the scroll as the page reads it: each tile's title, a gap as '|'
const scroll = albums => [...wrap(api.groupedAlbumsHtml(albums, a => `<b>${a.title}</b>`)).children]
  .map(el => el.classList.contains('group-gap') ? '|' : el.textContent).join(' ');
const own = t => ({ title: t, is_primary: true });
const feat = t => ({ title: t, is_primary: false });
const bucket = (t, primary = true) => ({ title: t, is_primary: primary, loose_artist_id: 'a-1' });
out.scroll = {
  all: scroll([own('A'), own('B'), feat('F'), bucket('O')]),
  no_featured: scroll([own('A'), bucket('O')]),
  no_own: scroll([feat('F'), feat('G'), bucket('O')]),
  bucket_alone: scroll([bucket('O')]),
  one_group: scroll([own('A'), own('B')]),
  others_bucket: scroll([own('A'), bucket('O'), bucket('P', false)]),
};
process.stdout.write(JSON.stringify(out));
"""


@pytest.fixture(scope="module")
def drawn():
    proc = subprocess.run([NODE, "-e", DRIVER, str(PAGE)], input=json.dumps({"code": CODE}),
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_the_loose_tracks_wear_the_artist_s_photo_then_the_first_file_s_art(drawn):
    for kind in ("mosaic", "tile", "row"):
        assert drawn["loose"][kind] == {"seen": ["/api/covers/photo/a-1", "/api/covers/by-media/7?v=2"],
                                        "hidden": True, "title": "Other tracks"}, kind


def test_with_no_file_art_the_photo_alone_and_then_the_title(drawn):
    for kind in ("mosaic", "tile", "row"):
        assert drawn["bare"][kind] == {"seen": ["/api/covers/photo/a-1"], "hidden": True,
                                       "title": "Other tracks"}, kind


def test_any_other_album_wears_its_own_cover_and_then_its_title(drawn):
    for kind in ("mosaic", "tile", "row"):
        assert drawn["release"][kind] == {"seen": ["/api/covers/c-9"], "hidden": True,
                                          "title": "Surface"}, kind


def test_an_album_without_a_cover_shows_its_title_on_every_shelf(drawn):
    """B-575: a square with the title and a bare one stood side by side."""
    for kind, square in drawn["none"].items():
        assert square == [["placeholder-badge", "No Sleeve"]], kind


def test_every_album_tile_draws_its_square_the_one_way():
    """The artist page's shelves and the editions are drawn inside their
    screens: they too name the one helper, and no tile spells its own."""
    assert SHELL.count('class="placeholder-badge"') == 1
    assert SHELL.count("${albumTileCover(") == 8
    drawn_squares = re.findall(r'<div class="(?:mosaic|album)-cover"\s+style=.*', SHELL)
    assert len(drawn_squares) == 8


def test_the_title_stands_only_where_no_picture_does():
    css = (REPO_ROOT / "backend" / "static" / "style.css").read_text(encoding="utf-8")
    assert "\nimg:not([hidden]) + .placeholder-badge { display: none; }\n" in css


def test_one_gap_stands_wherever_the_albums_group_changes(drawn):
    assert drawn["scroll"] == {
        "all": "A B | F | O",
        "no_featured": "A | O",
        "no_own": "F G | O",
        "bucket_alone": "O",
        "one_group": "A B",
        # another artist's loose tracks he is featured on stay in the group
        # of loose tracks, its tile's own badge saying whose
        "others_bucket": "A | O P",
    }
