"""The album page's line of the name in the files, and its "Wrong name?"
(ALBUM-WORD-1, B-666): the words stand in the field of Support's chat, for the
person to finish and to send; nothing is sent, and what he had typed there
stays. A node with no Support among its friends gives the words to copy.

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


CODE = "\n".join((
    _block("const typedHere = {", "\n  };\n"), _block("async function onceInFlight("), _block("function outLink("),
    _block("function outAnchor("), _block("function albumCreditHtml("), _block("function albumCreditText("),
    _block("function filesNameHtml("), _block("async function sayWrongName("), _block("function friendUrlKey("),
    _block("function copyButtonHtml("), _block("async function renderAlbum(")))

DRIVER = r"""
'use strict';
const { Window, Ev } = require(process.argv[process.argv.length - 1]);
const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const window = new Window({ innerWidth: 360, innerHeight: 800 });
const document = window.document;
const escapeHtml = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const SITE_URL = 'https://site.example', SVG_BACK = '', SVG_PLUS = '', SVG_PLAY = '';
// what else the page draws, not looked at here
const _reachKey = 'k', followReach = () => {}, albumOut = () => null, bandcampShopPage = () => null, albumArtistsHtml = () => '';
const coverPlaceholderColors = () => ({}), albumCoverImg = () => '', fmtDurationLong = () => '', trimLastFmTail = s => s, stripHtml = s => s;
const proseBlockHtml = () => '', wireProseBlock = () => {}, wireDetailHandlers = () => {}, updatePlayingHighlight = () => {}, followPlaces = () => {};
const asked = [], went = [], dialogs = [];
const fetch = async (url, opts = {}) => { asked.push((opts.method || 'GET') + ' ' + url);
  return { ok: true, text: async () => JSON.stringify(url.endsWith('/similar') ? { results: [] } : input.album) }; };
const findFriend = async is => input.friends.find(is) || null;
const navigate = to => went.push(to);
const notifyDialog = async d => { dialogs.push(d); };
eval(input.code + `
;(async () => {
  const root = document.createElement('div');
  document.body.appendChild(root);
  await renderAlbum(root, 'an-album');
  const line = root.querySelector('.album-files-name');
  const out = { line: line && line.textContent.replace(/\\s+/g, ' ').trim(), html: line && line.innerHTML, said: [] };
  if (input.typed !== undefined) typedHere.hold('chat:7', input.typed);
  for (let i = 0; line && i < input.taps; i++) {
    line.querySelector('button').dispatchEvent(new Ev('click', { bubbles: true }));
    for (let n = 0; n < 6; n++) await new Promise(r => setImmediate(r));
    out.said.push(typedHere.get('chat:7'));
  }
  console.log(JSON.stringify({ ...out, went, dialogs, sent: asked.filter(a => !a.startsWith('GET ')) }));
})().catch(e => { console.error(e); process.exit(1); });`);
"""

SUPPORT = {"id": 7, "source": "master", "chat_key": "5a7e"}
ADA = {"id": 3, "source": "invite", "chat_key": "ada"}
GROUP = "8f3c1b52-0d5e-4c7a-9a51-2f0c6f1f7d11"
ALBUM = {"id": "an-album", "is_owned": True, "title": "Harbour", "files_name": "The Legendary Harbour", "release_group": GROUP,
         "credit": [{"id": "a", "name": "Ada Quill", "join": " & "}, {"id": None, "name": "Friends", "join": ""}], "tracks": []}
FACTS = ("In Sautium: Harbour — Ada Quill & Friends\nIn my files: The Legendary Harbour\n"
         f"MusicBrainz: https://musicbrainz.org/release-group/{GROUP}")
WORDS = f"This album has the wrong name. It should be: \n\n{FACTS}"


def _page(album=None, friends=(ADA, SUPPORT), taps=1, **more):
    out = subprocess.run([NODE, "-e", DRIVER, str(PAGE)], capture_output=True, text=True, timeout=60, input=json.dumps(
        {"code": CODE, "album": {**ALBUM, **(album or {})}, "friends": friends, "taps": taps, **more}))
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_the_line_stands_where_the_files_say_another_name():
    assert _page(taps=0)["line"] == "In your files: The Legendary Harbour Wrong name?"
    assert _page({"files_name": None})["line"] is None
    assert _page({"is_owned": False, "files_name": None})["line"] is None
    tag = _page({"files_name": '<img src=x onerror="1">'}, taps=0)
    assert "<img" not in tag["html"] and '<img src=x onerror="1">' in tag["line"]


def test_wrong_name_puts_the_words_in_supports_field_and_sends_nothing():
    page = _page()
    assert page["said"] == [WORDS] and page["went"] == ["friends/chat/5a7e"]
    assert page["sent"] == [] and page["dialogs"] == []
    assert _page({"release_group": None})["said"] == [WORDS.rsplit("\n", 1)[0]]     # MusicBrainz has no such album
    # the field the words were held for is that chat's
    assert "const typedKey = `chat:${fid}`;" in _block("async function renderChatThread(")


def test_what_he_had_typed_there_stays_and_the_words_stand_once():
    page = _page(typed="Hello, one more thing.", taps=2)
    assert page["said"] == [f"Hello, one more thing.\n\n{WORDS}"] * 2
    finished = WORDS.replace("be: ", "be: The Legendary Harbour")
    assert _page(typed=finished)["said"] == [finished]


def test_with_no_support_among_the_friends_the_words_are_there_to_copy():
    page = _page(friends=[ADA])
    assert page["went"] == [] and page["said"] == [None] and page["sent"] == []
    (dialog,) = page["dialogs"]
    assert "There is no chat with Support here" in dialog["message"]
    assert 'href="https://github.com/the7oker/sautium/issues"' in dialog["message"]
    copied = dialog["message"].split('data-copy-text="')[1].split('"')[0]
    assert copied == WORDS.replace("&", "&amp;")
