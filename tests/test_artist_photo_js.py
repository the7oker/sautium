"""An artist's photo in the Web UI (PHOTO-FILL-1, PHOTO-FREE-2, DOORS-1), run under
Node on a page that runs app-shell's code as written (tests/dom_page.js): the
photo is asked of the node's route and lies over the initials; where there is
none, or not yet, the <img> wears the sleeve of his best-known own album
(covers/own-album), marked as one that stands in (`data-away`), and where
there is none of those hides, with no broken image in its place.

A photo the node had still to bring comes by itself: the node's word `photos`
names the artist and his picture, and every place of his on the page takes
it once the picture is loaded out of sight — what shows there stays until
then, and stays where it does not come. An artist the word does not name is
left alone. What was missing before the page's connection is asked for once
more at the connect, and at the node's empty word. An artist shown with none
is asked for by a signed request, which the photo's address is not. Every place that shows a
photo builds it the same way. The artist page's credit line and photo menu
say and offer what the node says of the photo it shows.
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
  const handlers = {}, probes = [], asks = [];
  // an image out of the page: the test says whether it loads
  class Image { constructor() { probes.push(this); } }
  const fetch = (url, init) => new Promise(answer => asks.push(
    { said: [init.method, url, JSON.parse(init.body)], answer: status => answer({ ok: status < 400, status }) }));
  const ctx = { window: win, document, console: { warn() {} }, Map, Set, Object, String, Image, encodeURIComponent, fetch,
                libraryWake: { onEvent: (name, fn) => { handlers[name] = fn; } } };
  vm.createContext(ctx);
  vm.runInContext(input.code + `
    this.__api = { artistAvatarInner, photoSrc, photoImg };`, ctx);
  // an artist's round place; with a cover, a loose tracks' tile (photoImg's own `cover`)
  const draw = (id, cover) => {
    const d = document.createElement('div');
    const initials = '<span class="initials">AC</span>';
    d.innerHTML = cover === undefined ? ctx.__api.artistAvatarInner(id, initials)
      : initials + ctx.__api.photoImg(id, { cover });
    document.body.appendChild(d);
    return d;
  };
  return { document, api: ctx.__api, handlers, probes, asks, draw };
}
// what the browser does when an <img> does not load: an error that does not bubble
const fail = d => d.querySelector('img').dispatchEvent(new Ev('error'));
const look = d => {
  const img = d.querySelector('img');
  return { img: img && (img.hidden ? 'hidden' : img.getAttribute('src')),
           sleeve: !!img && !img.hidden && img.hasAttribute('data-away'),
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
  out.no_photo = look(d);
  fail(d);
  out.no_sleeve = look(d);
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
  out.word = { probes: p.probes.length, asked: probe.src,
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
  out.withdrawn = { shows: [tile, cover, away, other].map(shows), asked: p.probes.slice(1).map(i => i.src),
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
  const tile = p.draw('a-1');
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
  p.handlers.photos({});                        // the node has more to give than before
  out.empty_word = p.probes.slice(2).map(i => i.src);
}
{ // the sleeve that was not there yet: only a place that shows nothing asks for it
  const p = page();
  const bare = p.draw('a-1'), worn = p.draw('a-1'), other = p.draw('b-2');
  [bare, bare, other, other].forEach(fail);
  p.handlers.photos({ 'a-1': 'sleeve' });
  out.sleeve_came = { shows: [bare, worn, other].map(shows), drawn_later: shows(p.draw('a-1')) };
}
(async () => { // who is shown with none is asked for, one request at a time
  const p = page();
  const settled = () => new Promise(done => setImmediate(done));
  const said = () => p.asks.map(a => a.said);
  const a = p.draw('a-1', '/c'), b = p.draw('b-2'), b2 = p.draw('b-2');
  const hero = p.document.createElement('div');
  hero.innerHTML = p.api.photoImg('c-3', { page: true });
  p.document.body.appendChild(hero);
  fail(a); fail(b); fail(hero); fail(b2);
  fail(a);                                      // the cover's own error asks for no photo
  await settled();
  out.wanted = { first: said() };
  p.asks[0].answer(204);
  await settled();
  out.wanted.gathered = said().slice(1);
  p.asks[1].answer(503);                        // the node did not take it
  await settled();
  out.wanted.refused = said().length;
  p.handlers.stream({ id: 'x' });               // asked again as the stream connects
  p.probes.forEach(i => i.onerror());
  await settled();
  out.wanted.again = said().slice(2);
  p.handlers.photos({ 'a-1': PIC });
  p.probes.at(-1).onload();
  p.asks[2].answer(204);
  await settled();
  out.wanted.after = said().slice(3);
  process.stdout.write(JSON.stringify(out));
})();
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


OWN = "/api/covers/own-album/a-1"


def test_the_photo_lies_over_the_initials(drawn):
    assert drawn["photo"] == {"img": A1, "sleeve": False, "initials": "AC"}


def test_with_no_photo_the_sleeve_of_his_own_album_marked_as_one_then_the_initials(drawn):
    assert drawn["no_photo"] == {"img": OWN, "sleeve": True, "initials": "AC"}
    assert drawn["no_sleeve"] == {"img": "hidden", "sleeve": False, "initials": "AC"}


def test_a_sleeve_that_comes_later_fills_the_places_that_show_nothing(drawn):
    assert drawn["sleeve_came"] == {"shows": [OWN, A1, "hidden"], "drawn_later": A1}


def test_a_loose_tracks_tile_gives_way_to_its_first_file_s_cover(drawn):
    assert drawn["with_cover_failed"] == {"img": COVER, "sleeve": True, "initials": "AC"}
    assert drawn["cover_failed_too"] == "hidden"


def test_with_no_artist_the_initials_alone(drawn):
    assert drawn["no_id"] == {"img": None, "sleeve": False, "initials": "AC"}


def test_the_artist_page_asks_at_the_person_s_priority(drawn):
    assert drawn["page"] == "/api/covers/photo/a%201?shown=page"


def test_the_node_s_word_fills_every_place_of_its_artist_and_no_other(drawn):
    """One load for the artist, by an address no answer kept from before
    stands for; until it is here each place shows what it showed."""
    word = drawn["word"]
    assert word["probes"] == 1
    assert word["asked"] == f"{A1}?picture={PIC}"
    assert word["before"] == [OWN, COVER, "/api/covers/own-album/b-2"]
    assert word["after"] == [f"{A1}?picture={PIC}"] * 2 + ["/api/covers/own-album/b-2"]
    assert word["drawn_later"] == f"{A1}?picture={PIC}"
    assert word["page_later"] == f"{A1}?shown=page&picture={PIC}"
    assert word["failed_again"] == OWN


def test_a_word_that_overtakes_the_page_s_own_not_yet_fills_the_tile_all_the_same(drawn):
    assert drawn["raced"] == {"between": OWN, "after": f"{A1}?picture={PIC}"}


def test_a_photo_picked_again_replaces_the_one_worn_once_it_is_loaded(drawn):
    assert drawn["again"] == {"before": f"{A1}?picture={PIC}", "after": f"{A1}?picture={PIC2}"}


def test_of_two_pictures_close_together_the_one_said_last_stands(drawn):
    assert drawn["overtaken"] == f"{A1}?picture={PIC2}"


def test_a_face_withdrawn_leaves_every_place_that_showed_it(drawn):
    """The sleeve, or the cover; a tile drawn later asks by another address
    than the face that went."""
    assert drawn["withdrawn"] == {"shows": [OWN, COVER, "/c", "/api/covers/photo/b-2"],
                                  "asked": [f"{A1}?picture=none"],         # what comes next, once
                                  "drawn_later": f"{A1}?picture=none"}


def test_the_artist_page_s_own_photo_asks_as_itself_at_a_connect(drawn):
    assert drawn["hero"] == {"first": A1, "again": f"{A1}?shown=page"}


def test_a_picture_that_does_not_load_changes_nothing(drawn):
    assert drawn["unloaded"] == OWN


def test_a_word_about_nobody_here_asks_for_nothing_and_a_screen_drawn_again_is_filled(drawn):
    assert drawn["elsewhere"] == {"none": 0, "probes": 1, "redrawn": f"{A1}?picture={PIC}"}


def test_a_connect_asks_once_for_each_photo_that_is_missing(drawn):
    assert drawn["connect"] == {"asked": [A1, "/api/covers/photo/b-2"],
                                "after": [A1, A1, "/c", "/api/covers/photo/c-3"]}
    assert drawn["empty_word"] == ["/api/covers/photo/b-2"]


def test_who_is_shown_with_no_photo_is_asked_for_by_a_signed_request(drawn):
    """An <img> cannot sign, and for one the node asks Wikimedia for nobody.
    Each artist once; what gathers while a request is out goes with the next;
    one the node did not take is asked again when the stream connects."""
    def ask(*shown):
        return ["POST", "/api/artists/photos", {"shown": [{"artist": i, "page": page} for i, page in shown]}]
    wanted = drawn["wanted"]
    assert wanted["first"] == [ask(("a-1", False))]
    assert wanted["gathered"] == [ask(("b-2", False), ("c-3", True))]
    assert wanted["refused"] == 2
    assert wanted["again"] == [ask(("a-1", False))]
    assert wanted["after"] == [ask(("b-2", False), ("c-3", True))]


def test_every_photo_the_page_shows_is_built_one_way():
    """The route's address is written once (photoSrc) and the <img> of a photo
    once (photoImg): the avatars, a loose tracks' tile, the artist page's
    hero and the genre's. What stands in his round place is written once too."""
    assert SHELL.count("/api/covers/photo/") == 1
    assert SHELL.count("/api/covers/own-album/") == 1
    callers = re.findall(r"photoSrc\(", SHELL)
    assert len(callers) == 4                # its definition, photoImg, and fillPhoto as it asks and as it is answered
    built = [m.start() for m in re.finditer(r"photoImg\(", SHELL)]
    assert len(built) == 5                  # its definition and the four places
    for place in ("artistAvatarInner", "albumCoverImg"):
        assert "photoImg(" in _function(place)
    assert "photoImg(d.id, { page: true })" in SHELL and "photoImg(topArtist.id" in SHELL


# ── the artist page: the credit and the menu ─────────────────────────────────

PAGE_CODE = "\n".join([
    "const SITE_URL = 'https://site.invalid';", _function("escapeHtml"), _function("outLink"), _function("outAnchor"), _function("sourceCreditHtml"), _function("photoCreditHtml"),
    _between("  function openPhotoMenu(", "  /* Popular-tracks rows"),
])

PAGE_DRIVER = r"""
'use strict';
const vm = require('node:vm');
const { Window, Ev } = require(process.argv[process.argv.length - 1]);
const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const tick = () => new Promise(r => setImmediate(r));

function page(photo, answers = {}) {
  const win = new Window({ innerWidth: 360, innerHeight: 800 });
  const document = win.document;
  const out = { fetched: [], toasts: [], wears: [], handlers: {}, menus: [], aborted: 0 };
  const ctx = { window: win, document, console, Object, String, JSON, Promise, encodeURIComponent,
    onceInFlight: (el, run) => run(),
    openModal: (html, settle) => {
      const el = document.createElement('div');
      el.innerHTML = html;
      out.menus.push(el);
      return { el, close: v => settle(v) };
    },
    notices: { toast: t => out.toasts.push(t) },
    wearsNow: (id, picture) => out.wears.push([id, picture]),
    photoAway: img => { img.hidden = true; img.dataset.away = ''; },
    libraryWake: { onEvent: (name, fn) => { out.handlers[name] = fn; return { abort: () => { out.aborted += 1; } }; } },
    fetch: async (url, opts = {}) => {
      out.fetched.push([opts.method || 'GET', url, typeof opts.body === 'string' ? opts.body : opts.body ? 'bytes' : null]);
      const a = answers[url];
      if (!a) throw new Error('offline');
      return { ok: a.status === undefined, json: async () => a };
    } };
  vm.createContext(ctx);
  vm.runInContext(input.code + '; this.__api = { sourceCreditHtml, wireArtistPhoto, photoCreditHtml };', ctx);
  const screen = document.createElement('div');
  screen.innerHTML = '<img data-photo="a-1"><button data-action="photo-menu"></button><div data-credit></div>';
  document.body.appendChild(screen);
  const line = screen.querySelector('[data-credit]');
  const paint = p => { line.innerHTML = ctx.__api.sourceCreditHtml({ lastfm: 'https://www.last.fm/music/X', photo: p }); };
  paint(photo);
  ctx.__api.wireArtistPhoto(screen, 'a-1', 'Chris <Rea>', photo, paint);
  const img = screen.querySelector('img');
  // a picture lands in the photo's place, whatever brought it
  const lands = async () => { img.hidden = false; delete img.dataset.away; img.dispatchEvent(new Ev('load')); await tick(); await tick(); };
  return { ...out, out, ctx, document, screen, img, lands, api: ctx.__api, credit: () => line.innerHTML,
    open: () => { screen.querySelector('button').click(); return out.menus[out.menus.length - 1]; } };
}
const acts = menu => [...menu.querySelectorAll('[data-photo-act]')].map(b =>
  [b.dataset.photoAct, b.querySelector('.sort-row-label').textContent]);
const tap = (menu, act) => menu.querySelector(`[data-photo-act="${act}"]`).click();
const { commons, none, own, refused } = input;
const base = '/api/artists/a-1/photo';
(async () => {
  const said = {};
  let p = page(commons);
  said.credit = p.credit();
  said.menus = [commons, none, own, refused].map(x => acts(page(x).open()));
  said.title = p.open().querySelector('h4').innerHTML;
  // "Not this photo" names the picture shown; the line goes with it, and what comes next is asked for
  p = page(commons, { [base + '/refuse']: refused });
  tap(p.open(), 'refuse');
  await tick(); await tick();
  said.refused = { fetched: p.out.fetched, credit: p.credit(), wears: p.out.wears, menu: acts(p.open()) };
  // a picture that lands brings its credit, with no word heard of it (a reconnect filled it)
  p = page(none, { [base]: commons });
  await p.lands();
  said.came = { fetched: p.out.fetched, credit: p.credit() === page(commons).credit(), shown: !p.img.hidden };
  // ... and where the node cannot say whose it is, it is put away
  p = page(none);
  await p.lands();
  said.unsaid = { shown: !p.img.hidden, away: p.img.hasAttribute('data-away') };
  p = page(commons);                  // the page holds the words of the one it shows
  await p.lands();
  said.known = { shown: !p.img.hidden, credit: p.credit() === page(commons).credit() };
  // a sleeve in the photo's place is no photo; a word that he wears none takes the credit
  p = page(commons, { [base]: refused });
  p.img.dataset.away = '';
  p.img.dispatchEvent(new Ev('load'));
  await tick();
  const sleeve = p.out.fetched.length;
  await p.out.handlers.photos({ 'b-2': null, 'a-1': 'p-9' });
  await tick();
  const others = p.out.fetched.length;
  p.out.handlers.photos({ 'a-1': null });
  await tick(); await tick();
  said.gone = { sleeve, others, asked: p.out.fetched.length, credit: p.credit().includes('photo-credit') };
  // the answer that comes last is of the picture that landed last
  const late = [];
  p = page(none);
  p.ctx.fetch = () => new Promise(r => late.push(said => r({ ok: true, json: async () => said })));
  p.img.dispatchEvent(new Ev('load')); p.img.dispatchEvent(new Ev('load'));
  late[1](commons); await tick(); late[0](none); await tick(); await tick();
  said.last = p.credit().includes('Dave');
  // a picture past the node's bound is not sent
  p = page(none);
  p.document.createElement = (orig => tag => { const el = orig(tag); if (tag === 'input') { el.click = () => { el.files = [{ size: 21 * 1024 * 1024 }]; el.dispatchEvent(new Ev('change')); }; } return el; })(p.document.createElement.bind(p.document));
  tap(p.open(), 'change');
  await tick(); await tick(); await tick();
  said.toolarge = { fetched: p.out.fetched.length, toast: p.out.toasts.map(t => t.text) };
  // refused by the node, and out of reach
  p = page(own, { [base + '/automatic']: { status: 422, detail: 'No <b>good</b>' } });
  tap(p.open(), 'automatic');
  await tick(); await tick();
  said.toast = p.out.toasts;
  // the page left: its word is let go
  p.screen.remove();
  p.ctx.window.dispatchEvent(new Ev('sautium:route'));
  said.left = p.out.aborted >= 1;
  said.titled = p.api.photoCreditHtml(commons.credit, { titled: true });
  said.public = p.api.photoCreditHtml({ ...commons.credit, by: null, licence: 'public domain', licence_url: null, cropped: false });
  process.stdout.write(JSON.stringify(said));
})().catch(e => { console.error(e); process.exit(1); });
"""

COMMONS = {"source": "commons", "picture": "p-1", "can_refuse": True, "can_revert": False, "credit": {
    "by": "Dave <i>Walker", "licence": "CC BY 2.0", "licence_url": "https://creativecommons.org/licenses/by/2.0/",
    "page": "https://commons.wikimedia.org/wiki/File:A%22.jpg", "title": "On stage", "cropped": True}}
NONE = {"source": None, "picture": None, "can_refuse": False, "can_revert": False, "credit": None}
OWN_PHOTO = {"source": "owner", "picture": "p-2", "can_refuse": False, "can_revert": True, "credit": None}
REFUSED = {**NONE, "can_revert": True}


@pytest.fixture(scope="module")
def said():
    proc = subprocess.run([NODE, "-e", PAGE_DRIVER, str(PAGE)], capture_output=True, text=True, timeout=60,
                          input=json.dumps({"code": PAGE_CODE, "commons": COMMONS, "none": NONE, "own": OWN_PHOTO,
                                            "refused": REFUSED}))
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.replace("&gt;", ">"))         # the page writes a lone ">" as it is


CREDIT = ('<span class="photo-credit">photo: <a href="https://commons.wikimedia.org/wiki/File:A%22.jpg" '
          'target="_blank" rel="noopener noreferrer">Dave &lt;i>Walker</a>, <a href="https://creativecommons.org/licenses/by/2.0/" '
          'target="_blank" rel="noopener noreferrer">CC BY 2.0</a>, cropped</span>')


def test_the_credit_line_names_the_author_the_licence_and_the_crop(said):
    assert CREDIT in said["credit"] and "Last.fm" in said["credit"]
    assert said["titled"].startswith('<span class="photo-credit"><a href="https://commons.wikimedia.org/wiki/File:A%22.jpg" '
                                     'target="_blank" rel="noopener noreferrer">On stage</a>: Dave &lt;i>Walker, ')
    assert said["public"].endswith("unknown author</a>, public domain</span>")


def test_the_menu_offers_what_can_be_done(said):
    change, refuse, back = (["change", "Change photo"], ["refuse", "Not this photo"], ["automatic", "Back to automatic"])
    assert said["menus"] == [[change, refuse], [change], [change, back], [change, back]]
    assert said["title"] == "Photo of Chris &lt;Rea>"


def test_not_this_photo_names_it_takes_its_credit_and_asks_for_the_next(said):
    assert said["refused"]["fetched"] == [["POST", "/api/artists/a-1/photo/refuse", '{"picture":"p-1"}']]
    assert "photo-credit" not in said["refused"]["credit"] and "Last.fm" in said["refused"]["credit"]
    assert said["refused"]["wears"] == [["a-1", None]]
    assert said["refused"]["menu"] == [["change", "Change photo"], ["automatic", "Back to automatic"]]


def test_a_picture_is_never_shown_large_without_its_words(said):
    """Whatever brought it — a word, a reconnect that filled what was missed —
    the credit is asked for as the picture lands; where nobody can say whose it
    is, it is put away until the next connect asks for it again."""
    assert said["came"] == {"fetched": [["GET", "/api/artists/a-1/photo", None]], "credit": True, "shown": True}
    assert said["unsaid"] == {"shown": False, "away": True}
    assert said["known"] == {"shown": True, "credit": True}
    assert said["last"]


def test_the_credit_goes_with_the_photo_and_a_sleeve_needs_none(said):
    assert said["gone"] == {"sleeve": 0, "others": 0, "asked": 1, "credit": False}


def test_a_picture_past_the_bound_is_not_sent(said):
    assert said["toolarge"] == {"fetched": 0, "toast": ["The picture is over 20 MB. Choose a smaller one."]}


def test_every_large_photo_is_followed_by_its_credit():
    """The artist page's hero, the genre page's and an artist's loose tracks'."""
    assert SHELL.count("followPhoto(screen, ") == 4             # its definition and the three
    assert "photoImg(topArtist.id" in SHELL and "followPhoto(screen, topArtist.id, null," in SHELL
    assert "followPhoto(screen, d.loose_artist_id, null," in SHELL


def test_a_refusal_of_the_node_is_said_and_the_page_left_lets_go(said):
    assert [(t["title"], t["text"]) for t in said["toast"]] == [("Photo not changed", "No &lt;b>good&lt;/b>")]
    assert said["left"]


def test_a_sleeve_in_a_round_place_is_drawn_as_a_sleeve_and_a_photo_from_a_fifth_down():
    css = (REPO_ROOT / "backend" / "static" / "style.css").read_text(encoding="utf-8")
    for place in (".artist-avatar", ".similar-avatar", ".d-artist-avatar"):
        assert re.search(re.escape(place) + r" img\[data-away\][^{]*\{[^}]*width: 68%", css), place
        assert re.search(re.escape(place) + r" img[^{\[]*\{ object-position: 50% 20%; \}", css), place
