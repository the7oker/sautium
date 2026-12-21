"""An artist's photo in the Web UI (B-328), run under Node on a page that runs
app-shell's code as written (tests/dom_page.js): the photo is asked of the
node's route, which answers with a redirect to Deezer's CDN; the <img>
sends no referrer and lies over the initials, so where the picture does not
load — no photo, the CDN out of reach, a first view offline — the <img>
goes and the initials show, with no broken image left in its place. Every
place that shows a photo builds it the same way. Skipped where Node is not."""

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


CODE = "\n".join([_line("  const PHOTO_IMG = "), _function("photoSrc"), _function("artistAvatarInner")])

DRIVER = r"""
'use strict';
const vm = require('node:vm');
const { Window } = require(process.argv[process.argv.length - 1]);
const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));

const win = new Window({ innerWidth: 360, innerHeight: 800 });
const document = win.document;
const ctx = { window: win, document, console, JSON, String };
vm.createContext(ctx);
vm.runInContext(input.code + `
  this.__api = { artistAvatarInner, photoSrc };`, ctx);
const api = ctx.__api;

// what the browser does when an image fails: its onerror attribute as written
function fail(img) {
  vm.runInContext('(function () {' + img.getAttribute('onerror') + '})', ctx).call(img);
}
const INITIALS = '<span class="initials">AC</span>';
const draw = (id, fallback) => {
  const d = document.createElement('div');
  d.innerHTML = api.artistAvatarInner(id, INITIALS, fallback);
  return d;
};
const look = d => {
  const img = d.querySelector('img');
  // the page models no src property: a handler's assignment is read as set
  return { img: img && { src: img.src ?? img.getAttribute('src'), referrer: img.getAttribute('referrerpolicy') },
           initials: d.querySelector('.initials') ? d.querySelector('.initials').textContent : null };
};

const out = {};
let d = draw('a-1');
out.photo = look(d);
fail(d.querySelector('img'));
out.photo_failed = look(d);
d = draw('a-1', '/api/covers/by-media/7');
fail(d.querySelector('img'));
out.with_fallback_failed = look(d);
out.no_id = look(draw(null));
out.page = api.photoSrc('a 1', true);
process.stdout.write(JSON.stringify(out));
"""


@pytest.fixture(scope="module")
def drawn():
    proc = subprocess.run([NODE, "-e", DRIVER, str(PAGE)], input=json.dumps({"code": CODE}),
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_the_photo_is_asked_of_the_node_with_no_referrer_over_the_initials(drawn):
    assert drawn["photo"] == {"img": {"src": "/api/covers/photo/a-1", "referrer": "no-referrer"},
                              "initials": "AC"}


def test_a_photo_that_does_not_load_leaves_the_initials_alone(drawn):
    assert drawn["photo_failed"] == {"img": None, "initials": "AC"}


def test_a_photo_that_does_not_load_gives_way_to_the_album_s_cover(drawn):
    assert drawn["with_fallback_failed"] == {
        "img": {"src": "/api/covers/by-media/7", "referrer": "no-referrer"}, "initials": "AC"}


def test_with_no_artist_the_initials_alone(drawn):
    assert drawn["no_id"] == {"img": None, "initials": "AC"}


def test_the_artist_page_asks_at_the_person_s_priority(drawn):
    assert drawn["page"] == "/api/covers/photo/a%201?shown=page"


def test_every_photo_the_page_shows_is_built_one_way():
    """The route's address is written once (photoSrc); every <img> that
    shows a photo carries PHOTO_IMG and removes itself, or falls back, on
    error — the artist page's hero and the genre's, the avatars, a loose
    tracks' tile."""
    assert SHELL.count("/api/covers/photo/") == 1
    uses = [m.start() for m in re.finditer(r"photoSrc\(", SHELL)]
    defined = SHELL.index("function photoSrc(")
    imgs = [SHELL[SHELL.rindex("<img", 0, at):SHELL.index(">", at)] for at in uses
            if at != defined + len("function ") and "<img" in SHELL[max(0, at - 120):at]]
    assert len(imgs) == 3, imgs       # the avatar, the artist page's hero, the genre's hero
    for img in imgs:
        assert "${PHOTO_IMG}" in img and "onerror=" in img, img
    loose = _function("albumCoverImg")
    assert "photoSrc(" in loose and "PHOTO_IMG" in loose
