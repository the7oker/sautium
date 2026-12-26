"""backend/static/app-shell.js under Node: what the pages say of the owner's
music with no file that opens here now (PI-NODE-2D §3.4, §9.1) — the album
screen's states (everything here; none here and this node streams; none
here and nothing streams; the mix), the Library screen's scan buttons and
folder list while a folder does not answer (F13, LIBRARY-FOLDERS-1), and
the open screen's payload asked again when what is reachable changes,
repainted only when it says otherwise. app-shell.js's own
functions, run as written against stand-ins for the DOM; skipped where Node
is not. No browser renders the page here."""

import json
import re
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


WORDS = "\n".join([
    _block("const NOT_HERE = {", "\n  };\n"),
    _block("function notHereWords(why) {"),
    _block("const REFUSED_FOLDER = {", "\n  };\n"),
    _block("function albumOut(d) {"),
    _block("function albumRowKind(t, out) {"),
])


def _node(script: str):
    out = subprocess.run([NODE, "-e", "'use strict';\n" + script], capture_output=True, text=True,
                         timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def _album(payload: dict) -> dict:
    return _node(WORDS + f"""
const d = {json.dumps(payload)};
const out = albumOut(d);
console.log(JSON.stringify({{ out, rows: d.tracks.map(t => albumRowKind(t, out)) }}));
""")


HERE, OUT = {"here": True}, {"here": False}


def test_an_album_all_here_is_the_page_as_it_was():
    assert _album({"is_owned": True, "away": None, "away_part": None, "tracks": [HERE, HERE]}) == {
        "out": None, "rows": ["file", "file"]}
    # a payload of before the field, and a not-owned album, read the same
    assert _album({"is_owned": True, "tracks": [{}]}) == {"out": None, "rows": ["file"]}
    assert _album({"is_owned": False, "away": None, "tracks": [{}]})["out"] is None


def test_an_album_all_out_on_a_node_that_streams_says_so_and_its_rows_stream():
    page = _album({"is_owned": True, "away": {"why": "disk", "streams": True}, "away_part": None,
                   "tracks": [OUT, OUT]})
    assert page["rows"] == ["stream", "stream"]
    assert page["out"] == {
        "all": True, "streams": True, "noPlay": False,
        "title": "On a disk that is not connected",
        "text": "Playing it now streams it: each track once in full — until the disk is back.",
        "button": "Its disk is not connected"}
    assert _node(WORDS + "console.log(JSON.stringify([notHereWords('disk').mark, "
                 "notHereWords('away').mark, notHereWords('refused').mark]));") == [
                     "not connected", "away", "cannot be read"]


def test_an_album_all_out_where_nothing_streams_refuses_play_on_the_page_with_the_sentence():
    page = _album({"is_owned": True, "away": {"why": "disk", "streams": False}, "away_part": None,
                   "tracks": [OUT, OUT]})
    assert page["rows"] == ["waits", "waits"]
    assert (page["out"]["noPlay"], page["out"]["title"], page["out"]["text"], page["out"]["button"]) == (
        True, "On a disk that is not connected", "It cannot play until the disk is connected.",
        "Its disk is not connected")
    away = _album({"is_owned": True, "away": {"why": "away", "streams": False}, "away_part": None,
                   "tracks": [OUT]})["out"]
    assert (away["noPlay"], away["title"], away["text"]) == (
        True, "Your copy is away", "It cannot play until its files are back.")


def test_an_album_partly_out_reads_each_row_by_its_own_file_and_keeps_play():
    page = _album({"is_owned": True, "away": None, "away_part": {"why": "disk", "streams": False},
                   "tracks": [HERE, OUT]})
    assert page["rows"] == ["file", "waits"]
    assert (page["out"]["all"], page["out"]["noPlay"]) == (False, False)
    assert page["out"]["text"] == "They cannot play until the disk is connected."
    streams = _album({"is_owned": True, "away": None, "away_part": {"why": "away", "streams": True},
                      "tracks": [OUT, HERE]})
    assert streams["rows"] == ["stream", "file"] and streams["out"]["noPlay"] is False


@pytest.mark.parametrize("streams,albums,tracks", [
    (True, "Its albums stream until it does: each track once in full.",
     "Its tracks in that folder stream until it does: each track once in full."),
    (False, "Its albums cannot play until it does.", "Its tracks in that folder cannot play until it does.")])
def test_an_album_in_a_folder_the_system_refuses_says_so_and_never_a_disk_to_connect(streams, albums, tracks):
    """B-615 a: nothing there is reconnected; the words are the notice's and
    the Library row's, the folder named (test_library_screen_js holds theirs)."""
    away = {"why": "refused", "refused": {"name": "/srv/music", "reason": "Permission denied"}, "streams": streams}
    said = {"title": "Sautium cannot read /srv/music", "button": "Sautium cannot read /srv/music",
            "text": f"The system does not let it (Permission denied). {albums}"}
    whole = _album({"is_owned": True, "away": away, "away_part": None, "tracks": [OUT]})
    assert whole == {"out": {"all": True, "streams": streams, "noPlay": not streams, **said},
                     "rows": ["stream" if streams else "waits"]}
    part = _album({"is_owned": True, "away": None, "away_part": away, "tracks": [HERE, OUT]})
    assert part["out"] == {"all": False, "streams": streams, "noPlay": False, **said,
                           "text": f"The system does not let it (Permission denied). {tracks}"}


LINE = "\n".join([
    _block("const STREAM_REASONS = {", "\n  };\n"),
    _block("function streamReason(code) {"),
    _block("function unstreamedLine(code) {"),
    _block("function streamLine(st) {"),
    WORDS,
])


def test_a_queue_row_of_his_copy_that_is_not_here_says_the_album_pages_words():
    """H1: a queued slot of his own copy that nothing here can play says what
    the album page says of it — never words of a stream; a not-owned slot
    where nothing streams says streaming's own; a fill's gap with no `why`
    keeps its line."""
    lines = _node(LINE + """
console.log(JSON.stringify([
  { state: 'failed', reason: 'not_here', why: 'away' },
  { state: 'failed', reason: 'not_here', why: 'disk' },
  { state: 'failed', reason: 'not_here', why: 'refused' },
  { state: 'failed', reason: 'not_here' },
  { state: 'failed', reason: 'off' },
  { state: 'waiting' },
].map(streamLine)));
""")
    assert lines == ["Your copy is away", "On a disk that is not connected",
                     "In a folder Sautium cannot read", "Its file is not here now",
                     "Doesn't stream here — streaming is off on this node", "Waiting"]


def test_a_track_heard_in_full_says_so_as_its_own_sentence_never_as_a_failure():
    """PREVIEW-OUT-1: a track whose one full listen is spent does not stream
    again — its queue row and its album row say so in the owner's words,
    never "Doesn't stream here"; every other reason keeps its line."""
    lines = _node(LINE + """
console.log(JSON.stringify([
  streamLine({ state: 'failed', reason: 'heard' }),
  unstreamedLine('heard'),
  unstreamedLine('nowhere'),
  unstreamedLine('excerpt_only'),
]));
""")
    assert lines == ["Heard in full — it streams once", "Heard in full — it streams once",
                     "Doesn't stream here — no streaming source has it",
                     "Doesn't stream here — couldn't be fetched"]


# The album screen's rows and header, on a stand-in of the DOM the screen
# draws: the rows' lines (applyPhantomMissing → paintStreamLines) and the
# header's mark (applyNotStreamable), as availability's answer paints them
HEARD_CODE = LINE + "\n" + "\n".join([
    _block("function applyPhantomMissing(screen, missing) {"),
    _block("function applyNotStreamable(screen, verdict) {"),
    _block("function paintStreamLines(screen) {"),
])
HEARD_DRIVER = r"""
const window = { streamSlots: { slots: %(slots)s } };
const el = () => {
  const classes = new Set();
  return { textContent: '', hidden: false, title: '', className: '',
           classList: { toggle(c, x) { if (x) classes.add(c); else classes.delete(c); },
                        contains: c => classes.has(c) } };
};
const document = { createElement: () => el() };
const rows = %(rows)s.map(tid => {
  const row = el(), line = el();
  row.querySelector = () => line;
  row.getAttribute = () => tid;
  row.line = line;
  return row;
});
const meta = { children: [], appendChild(c) { this.children.push(c); } };
const screen = {
  isConnected: true, dataset: { phantomAlbumId: 'alb' },
  querySelectorAll: () => rows,
  querySelector: sel => sel === '.album-meta-row' ? meta
    : sel === '.am-unstreamable' ? (meta.children[0] || null) : null,
};
applyPhantomMissing(screen, %(missing)s);
applyNotStreamable(screen, %(verdict)s);
const mark = meta.children[0] || null;
console.log(JSON.stringify({
  rows: rows.map(r => ({ line: r.line.textContent, hidden: r.line.hidden,
                         dimmed: r.classList.contains('is-unavailable') })),
  mark: mark && { text: mark.textContent, title: mark.title, cls: mark.className },
}));
"""


def _heard_screen(rows, missing, verdict, slots=()):
    return _node(HEARD_CODE + "\n" + HEARD_DRIVER % {
        "rows": json.dumps(rows), "missing": json.dumps(missing), "verdict": json.dumps(verdict),
        "slots": json.dumps(list(slots))})


def test_an_album_row_heard_in_full_is_dimmed_with_its_line_and_the_header_says_heard_in_full():
    """Availability's `heard` rows are dimmed, each with its own line; an
    album all of whose tracks are heard says "Heard in full" in its header,
    its title the sentence of why; any other verdict keeps "Doesn't stream
    here". A row whose slot the queue holds says the slot's state."""
    out = _heard_screen(["t1", "t2", "t3"],
                        [{"track_id": "t1", "reason": "heard"}, {"track_id": "t2", "reason": "nowhere"}],
                        None)
    assert out == {"rows": [
        {"line": "Heard in full — it streams once", "hidden": False, "dimmed": True},
        {"line": "Doesn't stream here — no streaming source has it", "hidden": False, "dimmed": True},
        {"line": "", "hidden": True, "dimmed": False}], "mark": None}
    out = _heard_screen(["t1", "t2"], [{"track_id": "t1", "reason": "heard"},
                                       {"track_id": "t2", "reason": "heard"}], {"reason": "heard"},
                        slots=[{"album_id": "alb", "track_id": "t2", "state": "waiting"}])
    assert [r["line"] for r in out["rows"]] == ["Heard in full — it streams once", "Waiting"]
    assert out["mark"] == {"text": "Heard in full", "title": "Each track has had its one full listen here.",
                           "cls": "am-unstreamable"}
    out = _heard_screen(["t1"], [{"track_id": "t1", "reason": "region"}], {"reason": "region"})
    assert out["mark"] == {"text": "Doesn't stream here", "title": "not available in this region",
                           "cls": "am-unstreamable"}


def test_a_play_none_of_whose_tracks_streams_again_is_an_info_toast_in_the_nodes_words():
    """The route's 404 `heard`: nothing is wrong — an info toast titled
    "Heard in full", the node's sentence its text, never the output's
    dialog."""
    words = "“Alyth” has had its one full listen and does not stream again."
    out = _node(UNAVAILABLE.replace("status: 503", "status: 404")
                % {"details": json.dumps([{"reason": "heard", "message": words}])})
    assert out == {"said": [False], "unavailable": [], "toasts": [
        {"kind": "info", "key": "player.heard", "title": "Heard in full", "text": words}]}


ROWS = WORDS + "\n" + _block("function albumOutRow(t, rowKind, albumId, lines, attrs = '') {") + r"""
const escapeHtml = s => String(s).replace(/</g, '&lt;').replace(/"/g, '&quot;');
const fmtDuration = s => `${s}s`;
const SVG_PLUS = '+';
const d = %(payload)s;
const out = albumOut(d);
const tag = html => html && html.replace(/\s+/g, ' ').trim();
console.log(JSON.stringify(d.tracks.map(t => {
  const html = tag(albumOutRow(t, albumRowKind(t, out), d.id, '<i>lines</i>'));
  if (!html) return null;
  const open = html.slice(0, html.indexOf('>') + 1);
  return { open, tap: /data-(track|media-file)-id=/.test(open), lines: html.includes('<i>lines</i>'),
           title: (html.match(/track-title-line">([^<]*)</) || [])[1],
           dur: (html.match(/track-dur-num">([^<]*)</) || html.match(/track-dur"[^>]*>([^<]*)</) || [])[1],
           add: html.includes('aria-label="Add to queue"'),
           state: html.includes('class="track-buffering"') }; })));
"""


def _rows(payload: dict) -> list:
    return _node(ROWS % {"payload": json.dumps(payload)})


def test_the_album_screen_draws_a_row_that_streams_as_a_not_owned_tracks_and_one_that_waits_with_no_tap():
    """The album screen's rows for a track with no file here now, drawn by
    the page's own function from a payload: where this node streams, the
    not-owned row's markup — tapped by track uuid under the album's id, its
    stream's line and its [+] there; where nothing streams, a row with no
    tap, no [+] and no stream line. A track that is here is the screen's
    own row (null)."""
    track = {"track_id": "t-1", "title": 'One "quoted"', "track_number": 1, "duration": 200}
    payload = {"id": "album-1", "is_owned": True, "away": None,
               "tracks": [{**track, "here": False}, {**track, "here": True, "media_file_id": 7}]}
    streams = _rows({**payload, "away_part": {"why": "disk", "streams": True}})
    assert streams[1] is None
    assert streams[0] == {
        "open": '<div class="track-row is-phantom-track" data-track-id="t-1" data-album-id="album-1">',
        "tap": True, "lines": True, "title": "One &quot;quoted&quot;", "dur": "200s", "add": True,
        "state": True}
    waits = _rows({**payload, "away_part": {"why": "away", "streams": False}})
    assert waits[1] is None
    assert waits[0] == {"open": '<div class="track-row is-out-track">', "tap": False, "lines": True,
                        "title": "One &quot;quoted&quot;", "dur": "200s", "add": False, "state": False}
    assert _rows({**payload, "away_part": None, "tracks": [{**track, "here": True}]}) == [None]


VARIANTS = WORDS + "\n" + _block("function variantLabel(v) {") + r"""
console.log(JSON.stringify(VARIANTS.map(variantLabel)));
"""


def test_the_variant_picker_names_a_copy_that_is_away_or_not_connected():
    """PI-NODE-2E H2: two copies a move left with the same specs and the
    same folder names read apart by their state, in the album page's
    words; a copy that is here reads as before."""
    rip = {"variant_id": 1, "sample_rate": 44100, "bit_depth": 16, "file_format": "FLAC",
           "location": "local", "directory_path": "/music/Mamanet/Frisson"}
    said = _node(VARIANTS.replace("VARIANTS.map", json.dumps([
        {**rip, "away": False, "here": True},
        {**rip, "away": True, "here": False},
        {**rip, "away": False, "here": False},
        {**rip, "away": False, "here": False, "refused": True},
        rip,                                                   # a payload of before the fields
        {**rip, "location": "hqplayer", "hqp_label": "Box", "away": False, "here": True},
    ]) + ".map"))
    base = "44.1 kHz · 16-bit · FLAC · Mamanet/Frisson"
    assert said == [base, f"{base} · away", f"{base} · not connected", f"{base} · cannot be read", base,
                    f"{base} · at Box"]


SESSION_ROWS = r"""
const escapeHtml = s => String(s).replace(/</g, '&lt;').replace(/"/g, '&quot;');
const fmtDuration = s => `${s}s`;
const SVG_PLUS = '+';
const d = %(payload)s;
const out = sessionOut(d);
console.log(JSON.stringify(d.tracks.map((t, i) => {
  const html = sessionTrackRow(t, i + 1, out, '<i>lines</i>').replace(/\s+/g, ' ').trim();
  return { open: html.slice(0, html.indexOf('>') + 1), lines: html.includes('<i>lines</i>'),
           rank: (html.match(/track-rank">([^<]*)</) || [])[1],
           dur: (html.match(/track-dur-num">([^<]*)</) || html.match(/track-dur"[^>]*>([^<]*)</) || [])[1],
           add: html.includes('aria-label="Add to queue"') }; })));
"""


def _session_rows(payload: dict) -> list:
    fns = "\n".join([WORDS] + [_block(head) for head in (
        "function albumOutRow(t, rowKind, albumId, lines, attrs = '') {", "function sessionOut(d) {",
        "function sessionTrackRow(t, n, out, lines) {")])
    return _node(fns + SESSION_ROWS.replace("%(payload)s", json.dumps(payload)))


def test_a_sessions_rows_draw_his_track_with_no_file_here_as_the_album_page_does():
    """PI-NODE-2E H5: in a Listening history session his own track with no
    file here now is the album page's out row — dimmed, no tap, no [+]
    where nothing streams; by track uuid under the slot's album where the
    node streams — and every other row is drawn as before."""
    owned = {"position": 1, "track_id": "t-1", "media_file_id": 7, "album_id": "al-1", "title": "One",
             "duration_seconds": 200, "is_phantom": False}
    phantom = {"position": 3, "track_id": "t-9", "media_file_id": None, "album_id": "al-2", "title": "Nine",
               "duration_seconds": 180, "is_phantom": True, "here": None, "why": None}
    here = {**owned, "here": True, "why": None}
    out = {**owned, "position": 2, "here": False, "why": "disk"}
    waits = _session_rows({"streams": False, "tracks": [here, out, phantom]})
    assert waits == [
        {"open": '<button class="track-row" data-media-file-id="7" data-position="1" type="button">',
         "lines": True, "rank": "1", "dur": "200s", "add": True},
        # every row carries its slot, an out row too: a tap chooses where Play starts (PLAYBACK-UI-1 B-158)
        {"open": '<div class="track-row is-out-track" data-position="2">', "lines": True, "rank": "2",
         "dur": "200s", "add": False},
        {"open": '<button class="track-row is-phantom-track" data-track-id="t-9" data-album-id="al-2" '
                 'data-position="3" type="button">', "lines": True, "rank": "3", "dur": "180s", "add": True},
    ]
    streams = _session_rows({"streams": True, "tracks": [here, out]})
    assert streams[0] == waits[0]
    assert streams[1] == {
        "open": '<div class="track-row is-phantom-track" data-track-id="t-1" data-album-id="al-1" data-position="2">',
        "lines": True, "rank": "2", "dur": "200s", "add": True}
    # every row here, or a payload of before the fields: the session as it was
    assert _session_rows({"tracks": [{**owned}, phantom]})[0] == waits[0]
    assert _session_rows({"streams": True, "tracks": [here]}) == [waits[0]]
    # the screen draws its rows by the function
    assert "trackParts.push(sessionTrackRow(t, n, out," in SOURCE


REPORTER = "\n".join(_block(head) for head in ("function cameTooLate(resp) {",
                                               "async function reportPlaybackResult(resp, body, word) {"))
TOAST = WORDS + "\n" + REPORTER + r"""
const toasts = [];
const notices = { toast: t => toasts.push(t) };
const escapeProfileHtml = s => String(s).replace(/</g, '&lt;');
const answerSays = () => true;
const TRANSPORT_WORDS = {};
const window = {};
const refused = detail => ({ ok: false, status: 409, headers: { get: () => null },
                             json: () => Promise.resolve({ detail }) });
(async () => {
  const said = [];
  for (const detail of %(details)s) {
    said.push(await reportPlaybackResult(refused(detail), { detail }, 'play'));
  }
  // a caller that has not read the body: the function reads it
  said.push(await reportPlaybackResult(refused(%(details)s[0]), undefined, 'play'));
  console.log(JSON.stringify({ said, toasts }));
})();
"""


def test_a_refused_tap_says_the_albums_words_as_a_toast():
    """A route's 409 `not_here`, as the page's own function reports it: a
    warning toast under one key, titled as the album titles that state,
    with the node's sentence — or, where it sent none, the album's own."""
    details = [
        {"reason": "not_here", "why": "disk",
         "message": "Night <Walks> cannot play until its disk is connected."},
        {"reason": "not_here", "why": "away"},
        {"reason": "not_here", "why": "refused",
         "message": "Night Walks cannot play until Sautium can read its folder."},
    ]
    out = _node(TOAST % {"details": json.dumps(details)})
    assert out["said"] == [False] * 4
    assert out["toasts"] == [
        {"kind": "warning", "key": "player.not_here", "title": "On a disk that is not connected",
         "text": "Night &lt;Walks> cannot play until its disk is connected."},
        {"kind": "warning", "key": "player.not_here", "title": "Your copy is away",
         "text": "It cannot play until its files are back."},
        {"kind": "warning", "key": "player.not_here", "title": "In a folder Sautium cannot read",
         "text": "Night Walks cannot play until Sautium can read its folder."},
        {"kind": "warning", "key": "player.not_here", "title": "On a disk that is not connected",
         "text": "Night &lt;Walks> cannot play until its disk is connected."},
    ]


UNAVAILABLE = WORDS + "\n" + REPORTER + r"""
const toasts = [], unavailable = [];
const notices = { toast: t => toasts.push(t) };
const reportOutputUnavailable = async d => { unavailable.push(d); };
const escapeProfileHtml = s => String(s);
const answerSays = () => true;
const TRANSPORT_WORDS = {};
const window = {};
const down = detail => ({ ok: false, status: 503, headers: { get: () => null },
                          json: () => Promise.resolve({ detail }) });
(async () => {
  const said = [];
  for (const detail of %(details)s) said.push(await reportPlaybackResult(down(detail), { detail }, 'play'));
  console.log(JSON.stringify({ said, toasts, unavailable }));
})();
"""


def test_a_queue_made_while_its_output_did_not_answer_is_said_by_the_status_alone():
    """B-485: a play's 503 `output_down` made its queue all the same — the
    status's lasting toast says it on every page; the tap's own answer adds
    nothing. A 503 that made nothing is the output-unavailable toast still."""
    words = "'Living room' is offline — turn it on, or pick another output in Settings → Audio output"
    details = [{"reason": "output_down", "queued": True, "message": words}, words]
    out = _node(UNAVAILABLE % {"details": json.dumps(details)})
    assert out == {"said": [False, False], "toasts": [], "unavailable": [words]}


FOLDERS = "\n".join([
    _block("const REFUSED_FOLDER = {", "\n  };\n"),
    "const SAFE_TO_PULL = 'safe';",
    "const fmtNum = n => String(n);",
    "const _count = (n, one, many) => `${fmtNum(n)} ${n === 1 ? one : many}`;",
    "const escapeProfileHtml = s => String(s).replace(/</g, '&lt;');",
    "const fmtPathForDisplay = s => s;",
    _block("const _listed = ", ";\n"),
    _block("const _awayOf = ", ";\n"),
    _block("const _holdsAway = ", ";\n"),
    _block("const _awayLine = ", ";\n"),
    _block("const _removeAwayLabel = ", ";\n"),
    _block("function _folderRow(f, streams, { several = false, idle = true } = {}) {"),
    _block("function _awayNow(lib) {"),
    _block("const _removeAllLabel = ", ";\n"),
    _block("function paintLibraryFolders(lib) {"),
])

FOLDERS_DRIVER = FOLDERS + r"""
const buttons = [{ disabled: false }, { disabled: false }];
const own = [{ dataset: { folderId: '1' }, disabled: false }, { dataset: { folderId: '2' }, disabled: false }];
const remove = { disabled: false, textContent: '' };
const why = { textContent: '', hidden: true };
const document = { querySelectorAll: sel => {
    if (sel === '[data-action="rescan-folder"], [data-action="remove-folder-away"]') return own;
    if (sel !== '[data-action="scan"], [data-action="scan-prune"]') throw new Error(sel);
    return buttons; },
  querySelector: sel => ({ '[data-action="remove-away"]': remove, '[data-away-why]': why })[sel] };
const disk = (id, connected) => ({ id, name: `STICK <${id}> · Music`, disk: true, connected, albums: 9,
                                   tracks: 94, forgettable: true, pullable: connected, away_copies: 1 });
const cases = %(cases)s;
console.log(JSON.stringify(cases.map(([folders, away, streams]) => {
  paintLibraryFolders({ folders, away });
  return { scan: buttons.map(b => b.disabled), own: own.map(b => b.disabled), remove: remove.disabled,
           label: remove.textContent, why: why.hidden ? null : why.textContent,
           rows: folders.map(f => _folderRow(f, streams)) };
})));
"""


def test_a_folder_the_system_refuses_is_not_called_not_connected():
    [out] = _node(FOLDERS_DRIVER % {"cases": "[[[{ ...disk(1, false), disk: false, refused: 'Permission denied' }], {}, false]]"})
    [row] = out["rows"]
    assert "Cannot be read · " in row and "Not connected" not in row
    assert ("The system does not let Sautium read this folder (Permission denied). "
            "Its albums cannot play until it does.") in row


def test_the_away_row_says_which_copies_wait_for_a_folder_sautium_cannot_read():
    """B-633: a folder the system refuses is no disk to connect; with both
    out, each says how many."""
    out = _node(FOLDERS_DRIVER % {"cases": """[
        [[{ ...disk(1, false), refused: 'Permission denied' }], { copies: 1, waiting: 1 }, false],
        [[{ ...disk(1, false), refused: 'Permission denied', away_copies: 3 }, disk(2, false)],
         { copies: 4, waiting: 4 }, false],
        [[{ ...disk(1, false), refused: 'Permission denied', away_copies: 0, away_files: 1 },
          { ...disk(2, false), away_files: 5 }], { copies: 1, files: 6 }, false]]"""})
    assert [case["why"] for case in out] == [
        "1 copy waits for a folder Sautium cannot read.",
        "1 copy waits for a disk that is not connected. 3 copies wait for a folder Sautium cannot read.",
        "1 copy and 5 files wait for a disk that is not connected. 1 file waits for a folder Sautium cannot read."]


def test_the_folder_list_says_each_folders_state_and_the_scans_wait_only_for_none():
    """LIBRARY-FOLDERS-1: a folder not connected is a dimmed row saying what
    its albums do meanwhile — stream where this node streams, else wait —
    never a red row; "Scan for new" and "Rescan" wait only while no folder
    answers; the Away row's Remove while no copy away can go now (FOLDER-
    AWAY-1: it counts what can), the line saying how many wait."""
    out = _node(FOLDERS_DRIVER % {"cases": json.dumps([
        [[{"id": 1, "connected": True}, {"id": 2, "connected": False}], {"copies": 2, "waiting": 1}, True],
        [[{"id": 1, "connected": False}, {"id": 2, "connected": False}], {"copies": 2, "waiting": 2}, False],
        [[], {}, False],
    ]).replace('{"id": 1, "connected": true}', 'disk(1, true)')
      .replace('{"id": 2, "connected": false}', 'disk(2, false)')
      .replace('{"id": 1, "connected": false}', 'disk(1, false)')})
    one_out, all_out, none = out
    assert (one_out["scan"], one_out["remove"], one_out["why"]) == (
        [False, False], False, "1 copy waits for a disk that is not connected.")
    # a folder's own Rescan and removal wait while it is out; the Away row's
    # Remove counts what can go now (FOLDER-AWAY-1 Q3)
    assert (one_out["own"], one_out["label"]) == ([False, True], "Remove the album away")
    connected, out_row = one_out["rows"]
    assert "status-dot green" in connected and "safe" in connected and "is-out" not in connected
    assert "STICK &lt;1>" in connected and "9 albums · 94 tracks" in connected
    assert "Forget this disk and its albums" in connected               # one removal, in or out (Q2)
    assert "is-out" in out_row and "status-dot dim" in out_row and "Not connected · " in out_row
    assert "Its albums stream until the disk is back" in out_row and "kind-error" not in out_row
    assert (all_out["scan"], all_out["own"], all_out["remove"]) == ([True, True], [True, True], True)
    assert "Its albums cannot play until the disk is back." in all_out["rows"][0]
    assert (none["scan"], none["remove"], none["why"]) == ([False, False], True, None)


REACH = "\n".join([
    "const _reachScreens = new Set();",
    _block("function followReach(screen, ask, text, rerender) {"),
    _block("function refreshReach(screen) {"),
    _block("async function askAgain(el, slot, key) {"),
    "let _reachKey = null;",
    _block("function reachChanged(said) {"),
])

REACH_DRIVER = REACH + r"""
let served = 'payload-1';
const fetched = [];
const fetch = url => { fetched.push(url); return Promise.resolve({ ok: true, text: () => Promise.resolve(served) }); };
const screen = { isConnected: true };
const left = { isConnected: false };                 // a screen the person left
followReach(left, '/api/albums/left', 'x', () => { throw new Error('a screen that left was drawn'); });
let painted = 0;
const paint = () => { painted += 1; followReach(screen, '/api/albums/a', served, paint); };
followReach(screen, '/api/albums/a', served, paint);
const settle = async () => { for (let i = 0; i < 4; i++) await new Promise(r => setTimeout(r, 0)); };
(async () => {
  const steps = [];
  const said = async key => { reachChanged({ key }); await settle(); steps.push([fetched.length, painted]); };
  await said('');                                     // the connect's word: the state the page loaded in
  await said('');                                     // a reconnect, nothing moved
  await said('9f2c');                                 // the folder went; the payload says the same
  await said('9f2c');
  served = 'payload-2'; await said('');               // it is back; the payload differs
  served = 'payload-3'; await said('9f2c');
  console.log(JSON.stringify(steps));
})();
"""


def test_a_new_word_of_what_is_reachable_asks_the_open_screens_payload_again_and_repaints_only_a_change():
    """The page follows the node's own word of what is reachable (`reach`
    on its stream — the recorded answer the payloads read), never the
    notice: a notice shown by a reader that gave up on a slow look flips
    nothing the payload reads, and the look landing later flipped no notice."""
    assert _node(REACH_DRIVER) == [[0, 0], [0, 0], [1, 0], [1, 0], [2, 1], [3, 2]]     # [asked, drawn]
    # the album and the artist screens name their payload
    assert "followReach(screen, url, text, loadAndRender);" in SOURCE
    artist = _block("async function renderArtist(root, artistId, selectedMbid, said = null) {")
    assert "const again = t => renderArtist(root, artistId, selectedMbid, t);\n" \
           "      followReach(screen, url, text, again);" in artist      # the new answer drawn as it came
    assert "window.addEventListener('sautium:reach', e => reachChanged(e.detail));" in SOURCE
    assert "reachNoticeChanged" not in SOURCE
    player = (REPO_ROOT / "backend" / "static" / "player.js").read_text(encoding="utf-8")
    assert "window.dispatchEvent(new CustomEvent('sautium:reach', { detail: msg.d }));" in player


TILE_DRIVER = WORDS + "\n" + _block("function albumCoverImg(item, attrs = '') {") + "\n" \
    + _block("function albumTileCover(item, title) {") + "\n" \
    + _block("function renderAlbumTile(item) {") + r"""
const escapeHtml = s => String(s == null ? '' : s);
const coverPlaceholderColors = () => ({ bg1: '#000', bg2: '#111' });
const coverUrl = () => '';
const opened = [];
const navigateToEntity = (kind, id) => opened.push([kind, id]);
const document = { createElement: () => {
  const classes = [], on = {};
  return { classList: { add: c => classes.push(c) }, classes, on, innerHTML: '', dataset: {},
           addEventListener: (name, fn) => { on[name] = fn; } }; } };
const draw = item => { const t = renderAlbumTile(item); t.on.click();
  if (t.dataset.albumId !== item.id) throw new Error('a tile without its album id');
  return { marked: t.classes.includes('is-not-here'),
           word: (t.innerHTML.match(/album-tile-out">([^<]*)</) || [])[1] || null,
           held: t.innerHTML.includes('album-tile-held'),
           phantom: t.classes.includes('is-phantom') }; };
console.log(JSON.stringify({
  here: draw({ id: 'a', title: 'Here', artist: 'A', not_here: null }),
  disk: draw({ id: 'b', title: 'Out', artist: 'A', not_here: 'disk' }),
  away: draw({ id: 'c', title: 'Away', artist: 'A', not_here: 'away' }),
  held: draw({ id: 'd', title: 'Held', artist: 'A', location: 'hqplayer' }),
  owned: draw({ id: 'e', title: 'His', artist: 'A', is_owned: true, not_here: null }),
  phantom: draw({ id: 'f', title: 'Not His', artist: 'A', is_owned: false, not_here: null }),
  opened,
}));
"""


def test_a_tile_of_an_album_that_is_out_keeps_its_place_dimmed_with_the_one_word():
    """PI-NODE-2D §3.4, §4.5, Q5: on "New in my collection" and the
    Recommendations rows an album whose disk is out, or whose copy is away,
    stays, marked; the tap opens its page as any tile's does."""
    out = _node(TILE_DRIVER)
    assert out["here"] == {"marked": False, "word": None, "held": False, "phantom": False}
    assert out["disk"] == {"marked": True, "word": "not connected", "held": False, "phantom": False}
    assert out["away"] == {"marked": True, "word": "away", "held": False, "phantom": False}
    assert out["held"] == {"marked": False, "word": None, "held": True, "phantom": False}
    assert out["opened"][:4] == [["album", "a"], ["album", "b"], ["album", "c"], ["album", "d"]]


def test_a_recommended_album_none_of_whose_files_is_his_is_dimmed_as_a_phantom():
    """B-416: the Recommendations and seed-pick rows hold albums with no
    owned file; the tile takes .is-phantom (the 0.55 dim every phantom tile
    has) by `is_owned` false alone — an owned album, or a row that does not
    say, stays solid — and never also the not-here mark, which is of his
    files. It opens its page as any tile does."""
    out = _node(TILE_DRIVER)
    assert out["owned"] == {"marked": False, "word": None, "held": False, "phantom": False}
    assert out["phantom"] == {"marked": False, "word": None, "held": False, "phantom": True}
    assert out["opened"][4:] == [["album", "e"], ["album", "f"]]
    css = (REPO_ROOT / "backend" / "static" / "style.css").read_text(encoding="utf-8")
    assert re.search(r"\.album-tile\.is-phantom \.album-cover\s*\{\s*opacity:\s*0\.55;", css)


SHELF_DRIVER = WORDS + "\n" + "\n".join([
    "const _reachScreens = new Set();",
    _block("function followReach(screen, ask, text, rerender) {"),
    _block("function refreshReach(screen) {"),
    _block("async function askAgain(el, slot, key) {"),
    _block("function markAlbumTile(tile, why) {"),
    _block("function albumTiles(root) {"),
    _block("async function askAlbumMarks(tiles) {"),
    _block("function setAlbumMarks(tiles, said) {"),
    _block("async function markShownAlbums(root, onSaid) {"),
    _block("function followAlbumMarks(row, onSaid) {"),
    "const _ownedFollowers = new Set();",
    "let _ownedKey = null;",
    _block("function followOwned(el, ask, text, rerender, key) {"),
    _block("async function homeShelf(sec, stands, url, fill, "
           "{ albums = true, place = null, files = true } = {}) {"),
]) + r"""
// A row of album tiles as the page holds it: each tile its id, its class
// and its mark's word — set in place, never made again.
const made = [];
const tile = (id, word = null) => {
  const t = { dataset: { albumId: id }, marked: word !== null, mark: null, isConnected: true };
  made.push(id);
  t.classList = { toggle: (c, on) => { if (c !== 'is-not-here') throw new Error(c); t.marked = on; } };
  const put = el => { t.mark = el; el.remove = () => { t.mark = null; }; };
  const cover = { querySelector: sel => { if (sel !== '.album-tile-out') throw new Error(sel); return t.mark; },
                  appendChild: put };
  if (word !== null) put({ className: 'album-tile-feat album-tile-out', textContent: word });
  t.querySelector = sel => { if (sel !== '.album-cover, .mosaic-cover') throw new Error(sel); return cover; };
  return t;
};
const shown = () => tiles.map(t => [t.dataset.albumId, t.marked, t.mark && t.mark.textContent]);
const document = { createElement: tag => { if (tag !== 'span') throw new Error(tag); return {}; } };
const tiles = [];
const row = { isConnected: true,
              querySelectorAll: sel => { if (sel !== '[data-album-id]') throw new Error(sel); return tiles; },
              replaceChildren: () => { if (made.length) throw new Error('the row was emptied'); } };
let away = {};
const asked = [];
const fetch = (url, opts) => {
  if (!opts) return Promise.resolve({ ok: true, text: () => Promise.resolve(JSON.stringify({ albums: [{ id: 'a' }, { id: 'b' }] })) });
  if (url !== '/api/home/albums-away' || opts.method !== 'POST') throw new Error(url);
  const ids = JSON.parse(opts.body).ids;
  asked.push(ids);
  const not_here = {};
  ids.forEach(id => { if (away[id]) not_here[id] = away[id]; });
  return Promise.resolve({ ok: true, json: () => Promise.resolve({ not_here }) });
};
(async () => {
  const steps = [];
  await homeShelf({ row }, () => {}, '/api/home/new-in-library?limit=20',
                  data => { data.albums.forEach(a => tiles.push(tile(a.id))); return data.albums.length; });
  const step = async () => { const drew = await refreshReach(row); steps.push({ drew, tiles: shown() }); };
  tiles.push(tile('c'));                        // a page scrolled in
  away = { c: 'disk', a: 'away' };
  // a page that lands while the answer is on its way keeps its own marks
  const landing = refreshReach(row);
  tiles.push(tile('d', 'not connected'));
  steps.push({ drew: await landing, tiles: shown() });
  await step();                                 // asked again, the new tile among them: 'd' is here
  await step();                                 // the same answer: nothing set
  away = {};
  await step();                                 // the disk is back
  console.log(JSON.stringify({ steps, asked, made }));
})();
"""


def test_a_home_shelf_sets_the_marks_of_the_tiles_it_shows_in_place_whatever_page_brought_them():
    """What is reachable changed: the shelf asks about the albums of the
    tiles on the page — the first page's and every page scrolled in — and
    sets each one's mark in place. No tile is made again and the row is
    never emptied, so nothing flickers and paging is untouched; a page that
    landed while the answer was on its way keeps the marks it came with."""
    out = _node(SHELF_DRIVER)
    assert out["made"] == ["a", "b", "c", "d"]                      # each tile made once
    assert out["asked"] == [["a", "b", "c"], ["a", "b", "c", "d"], ["a", "b", "c", "d"],
                            ["a", "b", "c", "d"]]
    first, second, third, last = out["steps"]
    assert first == {"drew": True, "tiles": [["a", True, "away"], ["b", False, None],
                                             ["c", True, "not connected"], ["d", True, "not connected"]]}
    assert second == {"drew": True, "tiles": [["a", True, "away"], ["b", False, None],
                                              ["c", True, "not connected"], ["d", False, None]]}
    assert third == {"drew": False, "tiles": second["tiles"]}
    assert last == {"drew": True, "tiles": [[i, False, None] for i in "abcd"]}
    home = _block("async function renderHome(root) {")
    # the shelves whose tiles are albums, the history's cards of one album among them
    for shelf in ("newSec, stands, '/api/home/new-in-library", "recSec, stands, '/api/home/recommendations",
                  "histSec, stands, '/api/home/listening-history"):
        assert f"homeShelf({shelf}?limit=20'," in home
    assert home.count("albums: false") == 1            # Favourite artists alone has none


def test_every_row_of_album_tiles_draws_the_mark_and_follows_it_in_place():
    """B-152, B-170: beyond Home's two shelves, every row that shows an album
    tile draws the mark at its load and sets it again in place when what
    opens here changes — the Listening-history row, Discovery's search
    Albums (each page it scrolls in asked as the first is) and its shuffle,
    Similar albums on an owned and a phantom album's page, a release
    group's editions. The artist page's tiles draw the payload's mark, and
    the page asks its payload again (followReach on the screen)."""
    block = _block("function renderDiscoveryBlock(screen, descriptor, data, params) {")
    assert "markShownAlbums(body);\n      followAlbumMarks(body);" in block
    paging = _block("function attachBlockPaging(screen, descriptor, body, cursor, params, spill) {")
    assert "if (descriptor.layout === 'albums') markShownAlbums(page);" in paging
    assert "followAlbumMarks(row);" in _block("function drawShuffle(row, text, key) {")
    assert "followAlbumMarks(slot);" in _block("async function loadPhantomSimilar(screen, albumId) {")
    album = _block("async function renderAlbum(root, albumId) {")
    assert "if (similarReach !== _reachKey) markShownAlbums(slot, noteSimilarMarks);\n" \
           "      followAlbumMarks(slot, noteSimilarMarks);" in album
    group = _block("async function renderReleaseGroup(root, groupId) {")
    assert "notHereWords(e.not_here).mark" in group and "followAlbumMarks(screen.querySelector('.h-scroll'));" in group
    artist = _block("async function renderArtist(root, artistId, selectedMbid, said = null) {")
    assert "notHereWords(a.not_here).mark" in artist and "${editionsBadge}${outBadge}</div>" in artist
    for draw in ("function renderAlbumTile(item) {", "function renderSessionTile(item) {",
                 "function renderAlbumRow(items) {", "function renderMosaicTile(item) {"):
        assert "notHereWords(" in _block(draw), draw


MEMO_DRIVER = WORDS + "\n" + "\n".join([
    "const _reachScreens = new Set();",
    "let _reachKey = 'k1';",
    _block("function followReach(screen, ask, text, rerender) {"),
    _block("function refreshReach(screen) {"),
    _block("async function askAgain(el, slot, key) {"),
    _block("function markAlbumTile(tile, why) {"),
    _block("function albumTiles(root) {"),
    _block("async function askAlbumMarks(tiles) {"),
    _block("function setAlbumMarks(tiles, said) {"),
    _block("async function markShownAlbums(root, onSaid) {"),
    _block("function followAlbumMarks(row, onSaid) {"),
]) + r"""
// The album page's Similar albums, as renderAlbum keeps them: read once,
// drawn again from what was read at every repaint of the page.
let similarItems, similarReach;
const noteSimilarMarks = said => {
  const asked = new Set(said.ids);
  (similarItems || []).forEach(a => {
    if (asked.has(a.album_id)) a.not_here = said.not_here[a.album_id] || null;
  });
  similarReach = _reachKey;
};
const document = { createElement: () => ({}) };
let away = {}, asked = 0;
const fetch = (url, opts) => {
  asked += 1;
  const not_here = {};
  JSON.parse(opts.body).ids.forEach(id => { if (away[id]) not_here[id] = away[id]; });
  return Promise.resolve({ ok: true, json: () => Promise.resolve({ not_here }) });
};
const slotOf = () => {
  const tiles = similarItems.map(a => {
    const t = { dataset: { albumId: a.album_id }, isConnected: true, marked: !!a.not_here, mark: null };
    t.classList = { toggle: (_c, on) => { t.marked = on; } };
    const cover = { querySelector: () => t.mark, appendChild: el => { t.mark = el; el.remove = () => { t.mark = null; }; } };
    t.querySelector = () => cover;
    return t;
  });
  return { tiles, isConnected: true, querySelectorAll: () => tiles };
};
const fill = slot => {
  if (similarReach !== _reachKey) markShownAlbums(slot, noteSimilarMarks);
  followAlbumMarks(slot, noteSimilarMarks);
};
(async () => {
  similarItems = [{ album_id: 'x', not_here: null }, { album_id: 'y', not_here: null }];
  similarReach = _reachKey;
  let slot = slotOf();
  fill(slot);
  const drawn = [asked];
  // the disk is pulled: the page repaints first (its own payload changed),
  // drawing its memo again, and the old slot's answer comes to no slot
  _reachKey = 'k2'; away = { y: 'disk' };
  slot.isConnected = false;
  slot = slotOf();
  fill(slot);
  await new Promise(r => setTimeout(r, 0));
  drawn.push(asked, slot.tiles.map(t => t.marked), similarItems.map(a => a.not_here));
  // repainted again with nothing moved since: drawn from the memo, nothing asked
  slot = slotOf();
  fill(slot);
  await new Promise(r => setTimeout(r, 0));
  drawn.push(asked, slot.tiles.map(t => t.marked));
  console.log(JSON.stringify(drawn));
})();
"""


def test_similar_albums_drawn_again_from_what_was_read_never_draw_an_old_mark():
    """The album page keeps its Similar albums once read and draws them
    again when it repaints — which it does when what opens here changes:
    their marks are read again then, and kept with the rows."""
    assert _node(MEMO_DRIVER) == [0, 1, [False, True], [None, "disk"], 1, [False, True]]


LEFT_DRIVER = REACH + r"""
const fetch = () => { throw new Error('a screen that left was asked about'); };
(async () => {
  let screen = { isConnected: false };              // a screen the person left
  followReach(screen, '/api/albums/a', 'x', () => {});
  const probe = new WeakRef(screen);
  screen = null;
  await new Promise(r => setTimeout(r, 0));
  global.gc();
  await new Promise(r => setTimeout(r, 0));
  const held = probe.deref() !== undefined;
  reachChanged({ key: '' });
  reachChanged({ key: '9f2c' });                    // the next word drops what was collected
  console.log(JSON.stringify({ held, followers: _reachScreens.size }));
})();
"""


def test_a_screen_the_person_left_is_let_go_whatever_the_node_says_later():
    """The followers are held weakly: a screen that left the page is the
    collector's at once — not kept, with its payload and its closures, until
    the folder's answer next moves."""
    out = subprocess.run([NODE, "--expose-gc", "-e", "'use strict';\n" + LEFT_DRIVER],
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == {"held": False, "followers": 0}
