"""The album page's line of the name in the files (ALBUM-WORD-1, B-666): said
where the node says the files call the album otherwise, a line of words with
nothing in it to press.

backend/static/app-shell.js's renderAlbum under Node, run as written on the
suite's small DOM. Skipped where Node is not."""

import json
import shutil
import subprocess

import pytest

from tests.conftest import REPO_ROOT

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")

SOURCE = (REPO_ROOT / "backend" / "static" / "app-shell.js").read_text(encoding="utf-8")
PAGE = REPO_ROOT / "tests" / "dom_page.js"


def _block(head: str, end: str = "\n  }\n") -> str:
    start = SOURCE.index(f"\n  {head}") + 1
    return SOURCE[start:SOURCE.index(end, start) + len(end)]


CODE = "\n".join((_block("function albumCreditHtml("), _block("function albumCreditText("),
                  _block("function filesNameHtml("), _block("async function renderAlbum(")))

DRIVER = r"""
'use strict';
const { Window } = require(process.argv[process.argv.length - 1]);
const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const window = new Window({ innerWidth: 360, innerHeight: 800 });
const document = window.document;
const escapeHtml = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const SVG_BACK = '', SVG_PLUS = '', SVG_PLAY = '';
// what else the page draws, not looked at here
const _reachKey = 'k', followReach = () => {}, albumOut = () => null, bandcampShopPage = () => null, albumArtistsHtml = () => '';
const coverPlaceholderColors = () => ({}), albumCoverImg = () => '', fmtDurationLong = () => '', trimLastFmTail = s => s, stripHtml = s => s;
const proseBlockHtml = () => '', wireProseBlock = () => {}, wireDetailHandlers = () => {}, updatePlayingHighlight = () => {}, followPlaces = () => {};
const fetch = async url => ({ ok: true, text: async () => JSON.stringify(url.endsWith('/similar') ? { results: [] } : input.album) });
eval(input.code + `
;(async () => {
  const root = document.createElement('div');
  document.body.appendChild(root);
  await renderAlbum(root, 'an-album');
  const line = root.querySelector('.album-files-name');
  console.log(JSON.stringify(line && { text: line.textContent, inside: line.children.map(e => e.tagName) }));
})().catch(e => { console.error(e); process.exit(1); });`);
"""


def _line(name, owned=True):
    album = {"id": "an-album", "is_owned": owned, "title": "Harbour", "files_name": name, "tracks": [],
             "credit": [{"id": "a", "name": "Ada Quill", "join": ""}]}
    out = subprocess.run([NODE, "-e", DRIVER, str(PAGE)], capture_output=True, text=True, timeout=60,
                         input=json.dumps({"code": CODE, "album": album}))
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@pytest.mark.parametrize("name", ["The Legendary Harbour", '<img src=x onerror="1"> & Sons'])
def test_the_line_says_the_name_the_files_have(name):
    assert _line(name) == {"text": f"In your files: {name}", "inside": ["BDI"]}


def test_no_line_where_the_files_say_no_other_name():
    assert _line(None) is None and _line(None, owned=False) is None
