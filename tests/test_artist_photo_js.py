"""An artist's photo in the Web UI (B-328, PHOTO-FILL-1), run under Node on a
page that runs app-shell's code as written (tests/dom_page.js): the photo is
asked of the node's route, which answers with a redirect to Deezer's CDN; the
<img> sends no referrer and lies over the initials, so where the picture does
not load — no photo, not yet, the CDN out of reach — the <img> hides, or
wears the album's cover, and keeps the photo's place, with no broken image
in it.

A photo the node had still to pick comes by itself: the node's word `photos`
names the artist and his picture, and every place of his on the page takes
it once the picture is loaded out of sight — what shows there stays until
then, and stays where it does not come. An artist the word does not name is
left alone. What was missing before the page's connection is asked for once
more at the connect. Every place that shows a photo builds it the same way.
Skipped where Node is not."""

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


def _between(start: str, end: str) -> str:
    at = SHELL.index(start)
    return SHELL[at:SHELL.index(end, at)]


def _function(head: str) -> str:
    start = SHELL.index(f"\n  function {head}(") + 1
    return SHELL[start:SHELL.index("\n  }\n", start) + len("\n  }")]


CODE = "\n".join([
    _function("escapeHtml"),
    _between("  const _photoSaid = new Map();", "  // An album tile's <img>"),
    _function("artistAvatarInner"),
    _between("  libraryWake.onEvent('photos',", "  // A page back from a trip re-opens its stream"),
])

DRIVER = r"""
'use strict';
const vm = require('node:vm');
const { Window, Ev } = require(process.argv[process.argv.length - 1]);
const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));

function page() {
  const win = new Window({ innerWidth: 360, innerHeight: 800 });
  const document = win.document;
  // an <img>'s src reflects its attribute; each address set is an ask
  Object.defineProperty(Object.getPrototypeOf(document.createElement('div')), 'src', {
    get() { return this.getAttribute('src'); }, set(v) { this.setAttribute('src', v); }, configurable: true });
  const handlers = {}, probes = [];
  // an image out of the page: the test says whether it loads
  class Image { constructor() { probes.push(this); } }
  const ctx = { window: win, document, console, Map, Set, Object, String, Image, encodeURIComponent,
                libraryWake: { onEvent: (name, fn) => { handlers[name] = fn; } } };
  vm.createContext(ctx);
  vm.runInContext(input.code + `
    this.__api = { artistAvatarInner, photoSrc, photoImg };`, ctx);
  const draw = (id, cover) => {
    const d = document.createElement('div');
    d.innerHTML = ctx.__api.artistAvatarInner(id, '<span class="initials">AC</span>', cover);
    document.body.appendChild(d);
    return d;
  };
  return { document, api: ctx.__api, handlers, probes, draw };
}
// what the browser does when an <img> does not load: an error that does not bubble
const fail = d => d.querySelector('img').dispatchEvent(new Ev('error'));
const look = d => {
  const img = d.querySelector('img');
  return { img: img && (img.hidden ? 'hidden' : img.getAttribute('src')),
           referrer: img && img.getAttribute('referrerpolicy'),
           initials: d.querySelector('.initials') ? d.querySelector('.initials').textContent : null };
};
const shows = d => look(d).img;
const PIC = 'ab'.repeat(16), PIC2 = 'cd'.repeat(16);
const out = {};
{
  const p = page();
  let d = p.draw('a-1');
  out.photo = look(d);
  fail(d);
  out.photo_failed = look(d);
  d = p.draw('a-1', '/api/covers/by-media/7');
  fail(d);
  out.with_cover_failed = look(d);
  fail(d);
  out.cover_failed_too = shows(d);
  out.no_id = look(p.draw(null));
  out.page = p.api.photoSrc('a 1', true);
}
{ // the word: two places of the artist, another artist's beside them
  const p = page();
  const tile = p.draw('a-1'), cover = p.draw('a-1', '/api/covers/by-media/7'), other = p.draw('b-2');
  [tile, cover, other].forEach(fail);
  p.handlers.photos({ 'a-1': PIC });
  const probe = p.probes[0];
  out.word = { probes: p.probes.length, asked: probe.src, referrer: probe.referrerPolicy,
               before: [tile, cover, other].map(shows) };
  probe.onload();
  out.word.after = [tile, cover, other].map(shows);
  // a tile drawn after the word asks for the picture it named
  out.word.drawn_later = shows(p.draw('a-1'));
  out.word.page_later = p.api.photoSrc('a-1', true);
  // ... and a photo that stops loading leaves its place again
  fail(tile);
  out.word.failed_again = shows(tile);
}
{ // the word before the "not yet" of the page's own ask, then the answer
  const p = page();
  const tile = p.draw('a-1');
  p.handlers.photos({ 'a-1': PIC });
  fail(tile);
  const between = shows(tile);
  p.probes[0].onload();
  out.raced = { between, after: shows(tile) };
}
{ // a photo picked again: the one worn stays until the new one is loaded
  const p = page();
  const tile = p.draw('a-1');
  p.handlers.photos({ 'a-1': PIC });
  p.probes[0].onload();
  p.handlers.photos({ 'a-1': PIC2 });
  const before = shows(tile);
  p.probes[1].onload();
  out.again = { before, after: shows(tile) };
}
{ // two pictures close together: the one said last stands, whichever loads last
  const p = page();
  const tile = p.draw('a-1');
  p.handlers.photos({ 'a-1': PIC });
  p.handlers.photos({ 'a-1': PIC2 });
  p.probes[1].onload();
  p.probes[0].onload();
  out.overtaken = shows(tile);
}
{ // a face withdrawn: its places let go of it, one that shows none is as it was
  const p = page();
  const tile = p.draw('a-1'), cover = p.draw('a-1', '/api/covers/by-media/7'), away = p.draw('a-1', '/c'),
        other = p.draw('b-2');
  fail(away);
  p.handlers.stream({ id: 'x' });               // the old face's answer still on its way
  p.handlers.photos({ 'a-1': null });
  p.probes[0].onload();
  out.withdrawn = { shows: [tile, cover, away, other].map(shows), probes: p.probes.length,
                    drawn_later: shows(p.draw('a-1')) };
}
{ // the artist page's own photo asks as itself at a connect too
  const p = page();
  const d = p.document.createElement('div');
  d.innerHTML = p.api.photoImg('a-1', { page: true });
  p.document.body.appendChild(d);
  fail(d);
  p.handlers.stream({ id: 'x' });
  out.hero = { first: shows(p.draw('a-1')), again: p.probes[0].src };
}
{ // a picture that does not load changes nothing
  const p = page();
  const tile = p.draw('a-1', '/api/covers/by-media/7');
  fail(tile);
  p.handlers.photos({ 'a-1': PIC });
  if (p.probes[0].onerror) p.probes[0].onerror();
  out.unloaded = shows(tile);
}
{ // a word about nobody on this page, several at once, a screen drawn again meanwhile
  const p = page();
  const tile = p.draw('a-1');
  fail(tile);
  p.handlers.photos({ 'z-9': PIC });
  const none = p.probes.length;
  p.handlers.photos({ 'a-1': PIC, 'b-2': PIC2 });
  tile.remove();
  const redrawn = p.draw('a-1');
  p.probes[0].onload();
  out.elsewhere = { none, probes: p.probes.length, redrawn: shows(redrawn) };
}
{ // a connect asks for what is missing, once an artist, and for nothing else
  const p = page();
  const a = p.draw('a-1'), a2 = p.draw('a-1'), b = p.draw('b-2', '/c'), c = p.draw('c-3');
  [a, a2, b].forEach(fail);
  p.handlers.stream({ id: 'x' });
  out.connect = { asked: p.probes.map(i => i.src) };
  p.probes[0].onload();
  out.connect.after = [a, a2, b, c].map(shows);
}
process.stdout.write(JSON.stringify(out));
"""

PIC, PIC2 = "ab" * 16, "cd" * 16
A1 = "/api/covers/photo/a-1"
COVER = "/api/covers/by-media/7"


@pytest.fixture(scope="module")
def drawn():
    proc = subprocess.run([NODE, "-e", DRIVER, str(PAGE)], input=json.dumps({"code": CODE}),
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_the_photo_is_asked_of_the_node_with_no_referrer_over_the_initials(drawn):
    assert drawn["photo"] == {"img": A1, "referrer": "no-referrer", "initials": "AC"}


def test_a_photo_that_does_not_load_leaves_the_initials_alone(drawn):
    assert drawn["photo_failed"] == {"img": "hidden", "referrer": "no-referrer", "initials": "AC"}


def test_a_photo_that_does_not_load_gives_way_to_the_album_s_cover(drawn):
    assert drawn["with_cover_failed"] == {"img": COVER, "referrer": "no-referrer", "initials": "AC"}
    assert drawn["cover_failed_too"] == "hidden"


def test_with_no_artist_the_initials_alone(drawn):
    assert drawn["no_id"] == {"img": None, "referrer": None, "initials": "AC"}


def test_the_artist_page_asks_at_the_person_s_priority(drawn):
    assert drawn["page"] == "/api/covers/photo/a%201?shown=page"


def test_the_node_s_word_fills_every_place_of_its_artist_and_no_other(drawn):
    """One load for the artist, by an address no answer kept from before
    stands for; until it is here each place shows what it showed."""
    word = drawn["word"]
    assert word["probes"] == 1
    assert (word["asked"], word["referrer"]) == (f"{A1}?picture={PIC}", "no-referrer")
    assert word["before"] == ["hidden", COVER, "hidden"]
    assert word["after"] == [f"{A1}?picture={PIC}"] * 2 + ["hidden"]
    assert word["drawn_later"] == f"{A1}?picture={PIC}"
    assert word["page_later"] == f"{A1}?shown=page&picture={PIC}"
    assert word["failed_again"] == "hidden"


def test_a_word_that_overtakes_the_page_s_own_not_yet_fills_the_tile_all_the_same(drawn):
    assert drawn["raced"] == {"between": "hidden", "after": f"{A1}?picture={PIC}"}


def test_a_photo_picked_again_replaces_the_one_worn_once_it_is_loaded(drawn):
    assert drawn["again"] == {"before": f"{A1}?picture={PIC}", "after": f"{A1}?picture={PIC2}"}


def test_of_two_pictures_close_together_the_one_said_last_stands(drawn):
    assert drawn["overtaken"] == f"{A1}?picture={PIC2}"


def test_a_face_withdrawn_leaves_every_place_that_showed_it(drawn):
    """The initials, or the cover; a tile drawn later asks past the redirect
    the browser kept to the face that went."""
    assert drawn["withdrawn"] == {"shows": ["hidden", COVER, "/c", "/api/covers/photo/b-2"], "probes": 1,
                                  "drawn_later": f"{A1}?picture=none"}


def test_the_artist_page_s_own_photo_asks_as_itself_at_a_connect(drawn):
    assert drawn["hero"] == {"first": A1, "again": f"{A1}?shown=page"}


def test_a_picture_that_does_not_load_changes_nothing(drawn):
    assert drawn["unloaded"] == COVER


def test_a_word_about_nobody_here_asks_for_nothing_and_a_screen_drawn_again_is_filled(drawn):
    assert drawn["elsewhere"] == {"none": 0, "probes": 1, "redrawn": f"{A1}?picture={PIC}"}


def test_a_connect_asks_once_for_each_photo_that_is_missing(drawn):
    assert drawn["connect"] == {"asked": [A1, "/api/covers/photo/b-2"],
                                "after": [A1, A1, "/c", "/api/covers/photo/c-3"]}


def test_every_photo_the_page_shows_is_built_one_way():
    """The route's address is written once (photoSrc) and the <img> of a photo
    once (photoImg): the avatars, a loose tracks' tile, the artist page's
    hero and the genre's."""
    assert SHELL.count("/api/covers/photo/") == 1
    assert SHELL.count("referrerpolicy=") == 1
    callers = re.findall(r"photoSrc\(", SHELL)
    assert len(callers) == 4                # its definition, photoImg, and fillPhoto as it asks and as it is answered
    built = [m.start() for m in re.finditer(r"photoImg\(", SHELL)]
    assert len(built) == 5                  # its definition and the four places
    for place in ("artistAvatarInner", "albumCoverImg"):
        assert "photoImg(" in _function(place)
    assert "photoImg(d.id, { page: true })" in SHELL and "photoImg(topArtist.id" in SHELL
