"""Whom an album is by on the pages that hold more than one (TILE-NAME-1,
B-674), under Node on a page that runs app-shell's code as written
(tests/dom_page.js): a Listening-history page heads each album's run of rows
as that album's page does, and a row names its artist wherever the header has
not said him; the editions' page writes MusicBrainz's credit, each name a
link to its artist, "Various Artists" text; an address it had for what is now
one album opens the album (TILE-GROUP-1). Skipped where Node is not."""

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
    start = SHELL.index(f"\n  {head}(") + 1
    return SHELL[start:SHELL.index("\n  }\n", start) + len("\n  }")]


# a page before 2026-12-26 has no headerArtist: its own rule is in renderSession
CODE = "\n".join([_function(f"function {name}") for name in
                  ("albumCreditHtml", "albumCreditText", "sessionActions", "sessionTrackRow", "headerArtist")
                  if f"\n  function {name}(" in SHELL]
                 + [_function("async function renderSession"), _function("async function renderReleaseGroup")])

DRIVER = r"""
'use strict';
const vm = require('node:vm');
const { Window } = require(process.argv[process.argv.length - 1]);
const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const win = new Window({ innerWidth: 360, innerHeight: 800 });
const document = win.document;
const opened = [], albums = [];
const ctx = {
  window: win, document, console, encodeURIComponent,
  escapeHtml: s => String(s ?? ''),
  coverPlaceholderColors: () => ({ bg1: '#111', bg2: '#222' }),
  coverUrl: () => '', albumTileCover: () => '', notHereWords: () => ({ mark: 'out' }),
  sessionOut: () => null, albumRowKind: () => null, albumOutRow: () => '',
  fmtSessionDate: () => '', fmtDuration: () => '', fmtDurationLong: () => '', modeShort: m => m,
  outAnchor: () => '', wireDetailHandlers() {}, wireSessionDot() {}, followAlbumMarks() {}, goBack() {},
  navigateToEntity: (kind, id) => opened.push([kind, id]),
  renderAlbum: async (_root, id) => { albums.push(id); },
  drawUnread(_screen, err) { throw err; }, httpError: r => new Error(String(r.status)),
  SVG_BACK: '', SVG_PLAY: '', SVG_RADIO: '', SVG_DISC: '', SVG_PLUS: '',
  fetch: async url => ({ ok: true, json: async () => input.pages[url] }),
};
vm.createContext(ctx);
vm.runInContext(input.code + '\nthis.__api = { renderSession, renderReleaseGroup };', ctx);

(async () => {
  const root = document.createElement('div');
  document.body.appendChild(root);
  const out = { sessions: {} };
  for (const url of Object.keys(input.pages).filter(u => u.includes('listening-history'))) {
    const id = url.split('/').pop();
    await ctx.__api.renderSession(root, id);
    out.sessions[id] = [...root.querySelector('.album-tracklist').children].map(el => {
      const text = sel => { const e = el.querySelector(sel); return e ? e.textContent : null; };
      return el.classList.contains('session-album-header')
        ? { album: text('.sah-title'), by: text('.sah-artist') }
        : [text('.track-title-line'), text('.track-artist-line')];
    });
  }
  await ctx.__api.renderReleaseGroup(root, 'g');
  const line = root.querySelector('.album-artist-line');
  out.editions = line && line.textContent;
  out.links = [...root.querySelectorAll('[data-artist-id]')].map(el => el.textContent);
  root.querySelectorAll('[data-artist-id]').forEach(el => el.click());
  out.opened = opened;
  await ctx.__api.renderReleaseGroup(document.createElement('div'), 'alone');
  await ctx.__api.renderReleaseGroup(document.createElement('div'), 'two');
  out.albums = albums;
  process.stdout.write(JSON.stringify(out));
})().catch(e => { console.error(e); process.exit(1); });
"""

VARIOUS = [{"id": None, "name": "Various Artists", "join": ""}]
PAIR = [{"id": "v", "name": "Vela Strand", "join": " & "}, {"id": "k", "name": "Kael Morrow", "join": ""}]
ONE = [{"id": "v", "name": "V. Strand", "join": ""}]
PEOPLE = {"v": "Vela Strand", "k": "Kael Morrow", "t": "Tessa Varga"}


def _slots(runs: list) -> dict:
    """A mix's page: `runs`, (album id, its credit, whom each of its rows is by)."""
    tracks = [{"position": n, "track_id": f"t{n}", "media_file_id": n, "title": f"{album}{n}", "album_id": album,
               "album_title": f"Album {album}", "artist_id": who, "artist": PEOPLE[who]}
              for n, (album, who) in enumerate((a, w) for a, _credit, whom in runs for w in whom)]
    counts = {w: sum(t["artist_id"] == w for t in tracks) for w in PEOPLE}
    return {"id": "s", "title": "Mix", "origin": "mix", "tracks": tracks,
            "artists": [{"id": w, "name": PEOPLE[w], "track_count": n}
                        for w, n in sorted(counts.items(), key=lambda x: -x[1]) if n],
            "credits": {album: credit for album, credit, _whom in runs}}


@pytest.fixture(scope="module")
def drawn():
    pages = {
        "/api/home/listening-history/runs": _slots([
            ("A", VARIOUS, ["v", "v", "t"]), ("B", ONE, ["v", "v", "t"]), ("C", PAIR, ["v", "v"]),
            ("D", PAIR, ["v", "k"]), ("E", PAIR, ["v"]), ("F", VARIOUS, ["t", "t"])]),
        "/api/home/listening-history/flat": _slots([("A", VARIOUS, ["v"]), ("B", ONE, ["v"]), ("C", PAIR, ["k"])]),
        # `artist`: what the page before read
        "/api/release-groups/g": {"id": "g", "name": "Salt Flats", "credit": PAIR + VARIOUS,
                                  "artist": {"id": "v", "name": "Vela Strand"}, "editions": []},
        "/api/release-groups/alone": {"id": "x", "name": "Salt Flats", "credit": PAIR,
                                      "editions": [{"album_id": "x", "track_count": 9}]},
        "/api/release-groups/two": {"id": "y", "name": "Salt Flats", "credit": PAIR,
                                    "editions": [{"album_id": a, "track_count": 9} for a in "yz"]},
    }
    run = subprocess.run([NODE, "-e", DRIVER, str(PAGE)], input=json.dumps({"code": CODE, "pages": pages}),
                         capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def test_each_albums_run_is_headed_by_whom_its_page_names_and_a_row_says_who_else(drawn):
    V, K, T = PEOPLE["v"], PEOPLE["k"], PEOPLE["t"]
    assert drawn["sessions"]["runs"] == [
        # two of three rows by one artist make him no owner of a compilation,
        # and under Various Artists every row says who plays
        {"album": "Album A", "by": "Various Artists"}, ["A0", V], ["A1", V], ["A2", T],
        {"album": "Album B", "by": "V. Strand"}, ["B3", None], ["B4", None], ["B5", T],
        # both rows by the same one of the header's two
        {"album": "Album C", "by": "Vela Strand & Kael Morrow"}, ["C6", None], ["C7", None],
        {"album": "Album D", "by": "Vela Strand & Kael Morrow"}, ["D8", V], ["D9", K],
        {"album": "Album E", "by": "Vela Strand & Kael Morrow"}, ["E10", V],
        {"album": "Album F", "by": "Various Artists"}, ["F11", T], ["F12", T]]


def test_a_session_of_single_tracks_keeps_the_tracks_own_artists(drawn):
    assert drawn["sessions"]["flat"] == [["A0", "Album A"], ["B1", "Album B"],
                                         ["C2", f"{PEOPLE['k']} · Album C"]]


def test_the_editions_page_links_every_name_of_the_credit_and_no_nobody(drawn):
    assert drawn["editions"] == "Vela Strand & Kael MorrowVarious Artists"
    assert drawn["links"] == ["Vela Strand", "Kael Morrow"]
    assert drawn["opened"] == [["artist", "v"], ["artist", "k"]]


def test_an_address_of_editions_that_are_now_one_album_opens_the_album(drawn):
    assert drawn["albums"] == ["x"]
