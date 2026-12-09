"""backend/static/app-shell.js under Node: Last.fm's notices under its text.
Its terms (4.2.4) ask the licence notices kept intact where its text is
shown, and the text's own CC BY-SA asks its attribution (LASTFM-LAZY-1, the
legal read of 2026-12-09): the page cuts them off the text as before and
shows them, small, after it — the server's `bio_notice` / `text_notice`
(lastfm.bio_notice), the link line linked to the catalogue page.
app-shell.js's own functions, run as written; skipped where Node is not."""

import json
import shutil
import subprocess

import pytest

from tests.conftest import REPO_ROOT

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")

SOURCE = (REPO_ROOT / "backend" / "static" / "app-shell.js").read_text(encoding="utf-8")


def _block(start: str, end: str = "\n  }\n") -> str:
    """The source from the line that begins with `start` through `end`."""
    at = SOURCE.index("\n  " + start) + 1
    return SOURCE[at:SOURCE.index(end, at) + len(end)]


PAGE = "\n".join([
    _block("function escapeHtml("),
    _block("function trimLastFmTail(text) {"),
    _block("function lastFmNoticeHtml(notice, url) {"),
    _block("function proseBlockHtml(summary, full, notice = '') {"),
])

NOTICE = ("Read more on Last.fm. User-contributed text is available under the Creative "
          "Commons By-SA License; additional terms may apply.")


def _node(script: str):
    out = subprocess.run([NODE, "-e", "'use strict';\n" + PAGE + script], capture_output=True,
                         text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_the_bio_shows_last_fms_notices_small_after_its_text():
    got = _node(f"""
const notice = lastFmNoticeHtml({json.dumps(NOTICE)}, 'https://www.last.fm/music/Adele');
console.log(JSON.stringify({{
  text: trimLastFmTail('Adele is a singer. ' + {json.dumps(NOTICE)}),
  block: proseBlockHtml('Adele is a singer.', 'Adele is a singer from London.', notice),
  unlinked: lastFmNoticeHtml('Read more on Last.fm', null),
  none: lastFmNoticeHtml(null, 'https://www.last.fm/music/Adele'),
}}));
""")
    assert got["text"] == "Adele is a singer."
    text_at = got["block"].index('<p class="bio">')
    notice_at = got["block"].index('<p class="bio-notice">')
    assert text_at < notice_at
    assert got["block"][notice_at:] == (
        '<p class="bio-notice"><a href="https://www.last.fm/music/Adele" target="_blank" '
        'rel="noopener">Read more on Last.fm</a>. User-contributed text is available under the '
        'Creative Commons By-SA License; additional terms may apply.</p>')
    assert got["unlinked"] == '<p class="bio-notice">Read more on Last.fm</p>'
    assert got["none"] == ""


def test_a_notice_and_its_link_are_escaped_as_text():
    got = _node("""
console.log(JSON.stringify([
  lastFmNoticeHtml('This article uses material from the Wikipedia article "<X>"', null),
  lastFmNoticeHtml('Read more on Last.fm', "https://www.last.fm/music/$&$'"),
]));
""")
    assert got == [
        '<p class="bio-notice">This article uses material from the Wikipedia article '
        '&quot;&lt;X&gt;&quot;</p>',
        '<p class="bio-notice"><a href="https://www.last.fm/music/$&amp;$&#39;" target="_blank" '
        'rel="noopener">Read more on Last.fm</a></p>']
