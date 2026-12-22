"""An artist's loose tracks on an album tile, in the Web UI (SINGLES-1 §3.5),
run under Node on a page that runs app-shell's code as written
(tests/dom_page.js): the tile wears the artist's photo, and where the node
has none, the first file's art; where neither loads the tile's gradient
shows. Any other album's tile is drawn as before. On an artist page's
Albums scroll one dashed gap stands wherever the group changes — his
releases, the ones he is featured on, his loose tracks — and none for a
group that is empty. Skipped where Node is not."""

import json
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
    _function("artSrc"),
    SHELL[SHELL.index("  const _photoSaid = new Map();"):SHELL.index("  // An album tile's <img>")],
    _function("coverUrl"),
    _function("albumCoverImg"),
    _function("renderAlbumTile"),
    _function("renderAlbumRow"),
    _function("renderMosaicTile"),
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
};
vm.createContext(ctx);
vm.runInContext(input.code + `
  this.__api = { renderAlbumTile, renderAlbumRow, renderMosaicTile, groupedAlbumsHtml };`, ctx);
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
  const seen = [img.src], referrer = img.getAttribute('referrerpolicy');
  for (let i = 0; i < 3 && !gone(img); i++) {
    fail(img);
    if (!gone(img)) seen.push(img.src);
  }
  return { seen, hidden: gone(img), referrer };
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
    """The photo's request names no referrer: it ends at Deezer's CDN (B-328)."""
    for kind in ("mosaic", "tile", "row"):
        assert drawn["loose"][kind] == {"seen": ["/api/covers/photo/a-1", "/api/covers/by-media/7"],
                                        "hidden": True, "referrer": "no-referrer"}, kind


def test_with_no_file_art_the_photo_alone_and_then_the_gradient(drawn):
    for kind in ("mosaic", "tile", "row"):
        assert drawn["bare"][kind] == {"seen": ["/api/covers/photo/a-1"], "hidden": True,
                                       "referrer": "no-referrer"}, kind


def test_any_other_album_wears_its_own_cover_as_before(drawn):
    for kind in ("mosaic", "tile", "row"):
        assert drawn["release"][kind] == {"seen": ["/api/covers/c-9"], "hidden": True,
                                          "referrer": None}, kind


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
