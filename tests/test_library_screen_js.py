"""backend/static/app-shell.js's Library screen under Node: when a wake of
the Library stream asks for the screen to be drawn again. A scan the screen
did not start — the folder's choice, the folder watcher — must show, an
Analyse the node will not have after all must go (B-556), and an
empty library's first scan must end in the library, not in "Run first scan"
(PI-NODE-2B item 8, U1). The line under the analysis rows promises an
analysis on this machine only on a node that makes one (B-488).
app-shell.js's own functions, run as written; skipped where Node is not."""

import json
import re
import shutil
import subprocess
import sys

import pytest

from tests.conftest import REPO_ROOT
from tests.test_console_command import console_command_js

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")

SOURCE = (REPO_ROOT / "backend" / "static" / "app-shell.js").read_text(encoding="utf-8")


def _function(head: str) -> str:
    start = SOURCE.index(f"\n  function {head} {{\n") + 1
    return SOURCE[start:SOURCE.index("\n  }\n", start) + len("\n  }")]


def _async(head: str) -> str:
    start = SOURCE.index(f"\n  async function {head} {{\n") + 1
    return SOURCE[start:SOURCE.index("\n  }\n", start) + len("\n  }")]


def _block(start: str, end: str) -> str:
    at = SOURCE.index(start)
    return SOURCE[at:SOURCE.index(end, at) + len(end)]


ANALYSES = re.search(r"\n(  const _libraryAnalyses = .*?;)\n", SOURCE).group(1)

DRIVER = r"""
'use strict';
%(analyses)s
%(drawn)s
%(stale)s
const SCAN = '[data-cancel-scan]', ENRICH = '[data-cancel-enrich]', EMPTY = '.empty-library';
const lib = (tracks, analysis = true, more = {}) => Object.assign(
  { total_tracks: tracks, analysis_available: analysis, last_scan_at: 'then' }, more);
// The screen as drawn: which marks it shows, and the numbers it was drawn with
const drawn = (shown, was) => ({ querySelector: sel =>
  sel === '[data-library-drawn]' ? { getAttribute: () => _libraryDrawn(was) }
  : shown.includes(sel) ? {} : null });
const cases = %(cases)s;
console.log(JSON.stringify(cases.map(c => {
  const now = lib(c.tracks, c.analysis !== false, c.now || {});
  const was = c.was === undefined ? now : lib(c.was, c.wasAnalysis !== false, c.wasMore || {});
  return _libraryStructureStale(drawn(c.shown.map(s => ({ SCAN, ENRICH, EMPTY })[s]), was), now, !!c.scan, !!c.enrich);
})));
"""


def _run(cases):
    script = DRIVER % {"analyses": ANALYSES + "\n" + _block("  const _holdsAway = ", ";\n"), "drawn": _function("_libraryDrawn(lib)"),
                       "stale": _function("_libraryStructureStale(root, lib, scanRunning, enrichRunning)"),
                       "cases": json.dumps(cases)}
    out = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


CASES = [
    # (what the screen shows, the library's tracks, scan running, analysis running, stale?)
    (["EMPTY"], 0, False, False, False),            # an empty library at rest
    (["EMPTY"], 0, True, False, True),              # the folder was chosen: its scan runs unseen
    (["EMPTY", "SCAN"], 0, True, False, False),     # the first scan, shown, nothing indexed yet
    (["EMPTY", "SCAN"], 40, True, False, True),     # its first tracks: no longer an empty library
    (["EMPTY"], 93, False, False, True),            # a scan too short to be seen running
    (["SCAN"], 93, False, False, True),             # a scan finished
    ([], 93, True, False, True),                    # the folder watcher started one
    ([], 93, False, False, False),                  # a library at rest
    ([], 0, False, False, True),                    # the library was emptied
    (["ENRICH"], 93, False, False, True),           # an analysis finished
    ([], 93, False, True, True),                    # an analysis started elsewhere
    (["ENRICH"], 93, False, True, False),
]


def test_the_library_screen_is_drawn_again_only_where_its_structure_is_stale():
    cases = [{"shown": shown, "tracks": tracks, "scan": scan, "enrich": enrich,
              # the screen was drawn with whatever made it show what it shows
              "was": 0 if "EMPTY" in shown else (tracks or 93)}
             for shown, tracks, scan, enrich, _ in CASES]
    assert _run(cases) == [stale for *_, stale in CASES]


def test_an_analysis_no_row_can_show_never_asks_for_a_redraw():
    """A node with no analysis of its own, or an empty library, draws no
    analysis row: a redraw could not show the run, and would be asked for at
    every wake."""
    assert _run([{"shown": [], "tracks": 93, "enrich": True, "analysis": False},
                 {"shown": ["EMPTY"], "tracks": 0, "enrich": True}]) == [False, False]


def test_a_redraw_follows_structure_and_never_the_numbers():
    """What moves the screen's structure with no worker running: the folders
    and their states, an Away block to add or take away, a first scan's time. The counts, the
    size and a later scan's time are written in place — they also move under
    an HQPlayer library's import and a background pass, whose wakes must not
    redraw the screen (review round 3)."""
    assert _run([
        {"shown": [], "tracks": 93, "now": {"away": {"albums": 200, "copies": 200}}, "was": 93},   # the Away block comes
        {"shown": [], "tracks": 93, "now": {"folders": [{"id": 1, "connected": False}]}, "was": 93},
        {"shown": [], "tracks": 93, "now": {"last_scan_at": ""}, "was": 93},                        # no scan on record
        {"shown": [], "tracks": 8187, "was": 10187},                              # only the counts moved
        {"shown": [], "tracks": 93, "now": {"last_scan_at": "now"}, "was": 93},   # a later scan's time
        {"shown": [], "tracks": 93, "now": {"total_size_bytes": "7"}, "was": 93},
        {"shown": [], "tracks": 93, "was": 93},
        {"shown": ["SCAN"], "tracks": 2093, "scan": True, "now": {"away": {"albums": 1, "copies": 1}}, "was": 93},
    ]) == [True, True, True, False, False, False, False, False]


def test_an_analyse_that_waits_for_the_models_is_drawn_again_only_where_they_do_not_come():
    """B-556: while the model stack is on its way in the block is drawn as the
    node will have it, its button pending. The landing moves nothing (the look
    turns ordinary where it stands); an install that failed draws the node it
    then is, and Try again the first again."""
    coming, none = {"models_coming": True}, {"models_coming": False}
    at_rest = {"shown": [], "tracks": 93, "was": 93}
    assert _run([
        {**at_rest, "analysis": False, "now": coming, "wasAnalysis": False, "wasMore": coming},
        {**at_rest, "analysis": True, "now": none, "wasAnalysis": False, "wasMore": coming},
        {**at_rest, "analysis": False, "now": none, "wasAnalysis": False, "wasMore": coming},
        {**at_rest, "analysis": False, "now": coming, "wasAnalysis": False, "wasMore": none},
    ]) == [False, False, True, True]


def test_the_analyse_button_and_the_switches_have_their_places_while_the_models_come():
    """The button carries the one mark the look is painted by, and the page
    paints it after the draw; the instruments' switch and "Re-analyze synced
    audio" need no model to be set, so they are ordinary."""
    block = SOURCE[SOURCE.index("\n  async function renderLibrary(root) {"):]
    block = block[:block.index("\n  }\n")]
    button = re.search(r'<button class="btn btn-secondary" data-action="enrich"[^>]*>', block).group(0)
    assert "data-needs-models" in button
    assert "const analysisAvailable = _libraryAnalyses(lib);" in block
    assert "paintNeedsModels();" in block[block.index("paintLibraryFolders(lib);"):]


AWAY_WORDS = "\n".join([_block("  const _listed = ", ";\n"), _block("  const _awayOf = ", ";\n"),
                        _function("_awayCount(away)")])
REASONS = "\n".join(["const consoleCommandHtml = args => (console.steps ? `<b>./sautium ${args}</b>` : '');",
                     _block("  const LEFT_OUT = {", "\n  };\n"), _block("  const NOT_ANALYSED = {", "\n  };\n"),
                     _block("  const leftOutTotal = ", ";\n"),
                     _function("leftOutWords(counts, most = Infinity, reasons = LEFT_OUT)")])


NUMBERS = r"""
'use strict';
const fmtNum = n => String(n), fmtBytes = n => n + ' B', fmtRelative = t => 'rel:' + t, fmtAbs = t => 'abs:' + t;
const escapeProfileHtml = s => String(s);
const _count = (n, one, many) => `${n || 0} ${n === 1 ? one : many}`;
const settingsGroup = g => g.rows.replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim(), PROFILE_ICONS = { chev: '' };
const _statCell = (label, value) => `[${label}=${value}]`;
%(cells)s
%(away)s
%(numbers)s
const made = sel => ({ textContent: 'old', innerHTML: 'old', dataset: {}, sel });
const els = {};
const root = { querySelector: sel => (els[sel] = els[sel] || made(sel)) };
const lib = { total_tracks: 8187, total_artists: 58, total_albums: 223, total_genres: 13, total_size_bytes: 4096,
              last_scan_at: 'T1', away: { albums: 180, copies: 200 },
              not_analysed: { no_decode: 4, too_short: 3 } };
_refreshLibraryNumbers(root, lib, false);
const first = { without: els['[data-not-analysed]'].innerHTML, stats: els['[data-library-stats]'].innerHTML, size: els['[data-library-size]'].textContent,
                scan: els['[data-library-last-scan]'].textContent, at: els['[data-library-last-scan-at]'].textContent,
                away: els['[data-library-away]'].textContent };
// the same numbers again: nothing is written
els['[data-library-stats]'].innerHTML = els['[data-not-analysed]'].innerHTML = 'untouched';
_refreshLibraryNumbers(root, lib, false);
// a scan runs: its "running…" stays
els['[data-library-last-scan]'].textContent = 'running…';
_refreshLibraryNumbers(root, Object.assign({}, lib, { last_scan_at: 'T2' }), true);
const again = [els['[data-library-stats]'].innerHTML, els['[data-not-analysed]'].innerHTML];
_refreshLibraryNumbers(root, Object.assign({}, lib, { not_analysed: {} }), true);
console.log(JSON.stringify({ first, again, none: els['[data-not-analysed]'].innerHTML,
                             running: els['[data-library-last-scan]'].textContent }));
"""


def test_the_numbers_are_written_where_they_stand_and_only_when_they_moved():
    script = NUMBERS % {"cells": _function("_libraryStatCells(lib)"), "away": AWAY_WORDS + REASONS,
                        "numbers": _function("_refreshLibraryNumbers(root, lib, scanRunning)")
                        + _function("_notAnalysedRow(counts)")}
    out = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == {
        "first": {"without": "Files not analysed 7 4 could not be decoded, 3 are shorter than 10 seconds.",
                  "stats": "[Tracks=8187][Artists=58][Albums=223][Genres=13]", "size": "4096 B",
                  "scan": "rel:T1", "at": "abs:T1",
                  "away": "200 copies away — 180 albums have no other copy"},
        "again": ["untouched", "untouched"], "none": "", "running": "running…"}


def test_an_empty_librarys_first_scan_is_shown_with_its_cancel_and_no_run_first_scan():
    start = SOURCE.index("const emptyState = ")
    block = SOURCE[start:SOURCE.index("const actions = ''", start)]
    assert "</div>`) + (scanRunning ? settingsGroup({ extra: scanActions }) : '');" in block
    assert "${scanRunning ? '' : `<button class=\"empty-cta\" data-action=\"scan\">" in block


# -- plugged disks in the folder sheet and under the folder's row (PI-NODE-2C §2.3, §9) ---------

DISKS = r"""
'use strict';
const escapeHtml = s => String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;')
  .replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
const fmtBytes = n => n + ' B', fmtPathForDisplay = p => p;
const window = { Sautium: { console: { kind: 'agent', folder: '/home/<user>/sautium' } } };
%(console)s
window.Sautium.consoleCommand = consoleCommand;
%(safe)s
%(copy)s
%(row)s
%(crumb)s
console.log(JSON.stringify({
  copies: %(volumes)s.map(unreadDiskCopy),
  rows: %(places)s.map(_folderPlaceRow),
  crumbs: %(crumbs)s.map(c => _folderCrumb(c[0], c[1])),
  safe: SAFE_TO_PULL,
}));
"""

# its albums are not connected while it is out — never "away" (LIBRARY-FOLDERS-1)
SAFE = "Sautium only reads this disk and writes nothing to it. You can unplug it at any time."
READS = "Sautium reads FAT, exFAT, NTFS and ext4 disks."


def _disks(volumes=(), places=(), crumbs=()):
    start = SOURCE.index("\n  const SAFE_TO_PULL = ") + 1
    script = DISKS % {"safe": SOURCE[start:SOURCE.index(";\n", start) + 1],
                      "copy": _function("unreadDiskCopy(d)"), "row": _function("_folderPlaceRow(p)"),
                      "crumb": _function("_folderCrumb(at, disk)"), "console": console_command_js(),
                      "volumes": json.dumps(list(volumes)), "places": json.dumps(list(places)),
                      "crumbs": json.dumps(list(crumbs))}
    out = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


SHEET = r"""
'use strict';
const escapeHtml = s => String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;')
  .replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
const escapeProfileHtml = escapeHtml, fmtNum = String, _folderCrumb = at => at, _folderPlaceRow = p => p.path;
const PROFILE_ICONS = { close: '' }, addGearDrag = () => {}, onceInFlight = (el, f) => f();
let wake;
const libraryWake = { on: f => { wake = f; return { abort() {} }; } };
const window = { Sautium: { console: %(place)s } };
%(console)s
window.Sautium.consoleCommand = consoleCommand;
let sheet;
const el = () => { const kids = {}; return {
  dataset: {}, style: {}, hidden: false, innerHTML: '', textContent: '', addEventListener(t, f) { this[t] = f; },
  querySelector(sel) { return kids[sel] = kids[sel] || el(); }, remove() {} }; };
const document = { querySelector: () => null, body: { appendChild: o => { sheet = o; } }, createElement: () => {
  const o = el(), child = o.querySelector.bind(o);
  // the one part the sheet is made with words in: as the browser would read it back
  o.querySelector = sel => { const c = child(sel);
    if (sel === '[data-unlisted]' && !c.read) { c.read = true;
      c.innerHTML = o.innerHTML.match(/data-unlisted[^>]*hidden>([^]*?)<\/p>/)[1]; }
    return c; };
  return o; } };
const fetch = async url => url.includes('locked')
  ? { ok: false, json: async () => ({ detail: 'Sautium may not open that folder: …' }) }
  : { ok: true, json: async () => url.includes('under=')
      ? { under: '/mnt/a', parent: null, folders: [], audio_files: 3 } : { under: null, places: %(places)s } };
%(sheet)s
(async () => {
  openMusicFolderSheet(() => {});
  await new Promise(setImmediate);
  const said = () => { const p = sheet.querySelector('[data-unlisted]'); return p.hidden ? null : p.innerHTML; };
  const places = said(), crumb = sheet.querySelector('[data-crumb]').textContent;
  const tap = async path => {
    sheet.querySelector('[data-list]').click({ target: { closest: () => ({ dataset: { path } }) } });
    for (let i = 0; i < 9; i++) await new Promise(setImmediate); };
  const why = () => sheet.querySelector('[data-msg]').textContent;
  await tap('/mnt/locked');
  const refused = [why()];
  wake();                               // the list of places read again: the reason stays
  for (let i = 0; i < 9; i++) await new Promise(setImmediate);
  refused.push(why(), said() !== null);
  await tap('/mnt/a');
  console.log(JSON.stringify({ crumb, places, refused, why: why(), folder: said() }));
})();
"""


def _sheet(place, places=()):
    script = SHEET % {"place": json.dumps(place), "places": json.dumps(list(places)), "console": console_command_js(),
                      "sheet": _function("copyButtonHtml(attr, label)") + _function("consoleCommandHtml(args)")
                      + _function("unlistedFolderHtml()") + _function("openMusicFolderSheet(onChosen, startAt)")}
    out = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_the_folder_sheet_says_how_a_folder_it_does_not_list_is_named():
    """A person whose music lies in the machine's own folder (a NAS's) met
    "No disk is plugged in, and no folder was named" and no way on, first
    install of a stranger's kind, 2026-12-27: the step is under the list of
    places, with places in it or none, and gone inside a folder."""
    step = "cd /srv/sautium && ./sautium --music /path/to/your/music"
    for places in ([], [{"kind": "disk", "path": "/media/sautium/x"}]):
        said = _sheet({"kind": "agent", "folder": "/srv/sautium"}, places)
        assert said["crumb"].startswith("Where is your music?" if places else "No disk is plugged in")
        assert said["places"].startswith("Is your music in a folder that is not listed here, or on a disk that does not "
                                         "appear? On the machine that runs Sautium, run "
                                         f"<code>{step.replace('&', '&amp;')}</code> <button")
        assert said["places"].endswith("</button>, with the path of that folder: it then appears here.")
        assert said["folder"] is None
        # A folder that does not open says why, until the next tap
        assert said["refused"] == ["Sautium may not open that folder: …"] * 2 + [True] and said["why"] == ""
    # A node with no such step says none
    assert _sheet({"kind": "by_hand", "folder": None})["places"] is None


def test_an_unread_disk_is_said_by_what_it_is_and_its_label_is_a_strangers_text():
    copies = _disks(volumes=[
        {"label": "Elements <img src=x onerror=alert(1)>", "format": "exFAT", "mounts": True},
        {"label": "Win", "format": "NTFS", "mounts": True, "driver": "ntfs3"},
        {"label": "Mac", "format": "APFS", "mounts": False},
        {"label": None, "format": None, "mounts": False},
        {"label": "Win", "format": "NTFS", "mounts": True, "driver": "ntfs-3g"},
    ])["copies"]
    assert {c["title"] for c in copies} == {"A disk could not be read"}
    assert copies[0]["text"] == ("Elements &lt;img src=x onerror=alert(1)&gt; is formatted as exFAT, which this "
                                 "machine could not open. It is not in your library.")
    assert copies[0]["row"] == "exFAT, could not be read"
    # NTFS the kernel's driver refused: the machine has no ntfs-3g, and the setup shows how to add it —
    # in the node's folder (B-303), a text the page escapes
    assert copies[1]["text"] == ("Win is an NTFS disk this machine could not open. On the machine, run "
                                 "cd &#39;/home/&lt;user&gt;/sautium&#39; &amp;&amp; ./sautium --steps: it shows how "
                                 "to add NTFS support. Then plug the disk in again.")
    # ...and one ntfs-3g itself refused is said as any failed mount
    assert copies[4]["text"] == ("Win is formatted as NTFS, which this machine could not open. "
                                 "It is not in your library.")
    assert copies[2]["text"] == f"Mac is formatted as APFS. {READS}"
    assert (copies[2]["row"], copies[2]["sub"]) == ("APFS", READS)
    assert copies[3]["text"] == f"This disk is in a format this machine does not know. {READS}"


def test_a_disk_no_one_format_is_found_on_is_said_by_which_of_the_two_it_is():
    """The automount's two words (PI-NODE-2D §5, §9.4): the marks of two
    formats, or none found. No label came with either; the toast and the
    sheet's row say the same sentence."""
    told = "Sautium cannot tell what is on it."
    two = ("It carries the marks of two formats (a quick format over an older one); formatting it again in full "
           "on your computer clears them.")
    none = "It may be empty, or in a format this machine does not know."
    volume = {"label": None, "format": None, "mounts": False, "driver": None}
    out = _disks(volumes=[dict(volume, unclear="ambivalent"), dict(volume, unclear="unknown")],
                 places=[dict(volume, path=None, name="sda1", kind="unread", size_bytes=None, unclear="ambivalent"),
                         dict(volume, path=None, name="sdb", kind="unread", size_bytes=None, unclear="unknown")])
    assert [c["text"] for c in out["copies"]] == [f"A disk — {told} {two}", f"A disk — {told} {none}"]
    assert {c["title"] for c in out["copies"]} == {"A disk could not be read"}
    for row, sub in zip(out["rows"], (two, none)):
        assert "A disk <span" in row and f"— {told}</span>" in row and sub in row
        assert "data-path" not in row and "<button" not in row and "unknown format" not in row
        assert "sda1" not in row and "sdb" not in row               # the kernel's name is nothing to a person


def test_the_folder_sheets_rows_a_disk_to_open_with_its_line_and_a_volume_only_to_read():
    out = _disks(places=[
        {"path": "/media/sautium/4A21", "name": "4A21", "kind": "disk", "label": "Elements <b>",
         "size_bytes": 512, "read_only": True},
        {"path": "/srv/music", "name": "/srv/music", "kind": "disk", "label": None, "size_bytes": 9,
         "read_only": False},
        {"path": "/mnt/sautium-5678", "name": "/mnt/sautium-5678", "kind": "folder", "label": None,
         "size_bytes": None, "empty": True, "held": True},
        {"path": "/home/pi/Music", "name": "/home/pi/Music", "kind": "folder", "label": None,
         "size_bytes": None, "empty": False},
        {"path": None, "name": "sda1", "kind": "unread", "label": "<i>Win</i>", "size_bytes": None,
         "format": "NTFS", "mounts": True},
    ])
    plugged, written, gone, folder, unread = out["rows"]
    assert out["safe"] == SAFE
    assert 'data-path="/media/sautium/4A21"' in plugged and "Elements &lt;b&gt;" in plugged
    assert "— 512 B" in plugged and SAFE in plugged
    # a disk the machine mounted to write goes by its path, and is not said to be safe to pull
    assert ">/srv/music <" in written and "— 9 B" in written and SAFE not in written
    assert "Empty — its disk is not mounted, or the folder was removed." in gone
    assert "Empty" not in folder and SAFE not in folder and 'data-path="/home/pi/Music"' in folder
    # no path, no button: a row to read
    assert "data-path" not in unread and "<button" not in unread and "data-unread" in unread
    assert "&lt;i&gt;Win&lt;/i&gt;" in unread and "— NTFS, could not be read" in unread
    assert "<i>" not in unread


def test_a_disk_with_no_label_is_named_by_what_it_is_and_its_uuid_is_nowhere():
    """PI-NODE-2C F9: the mount point's name is the disk's UUID, which is
    nothing to a person — in the list and in the line that says where the
    sheet stands."""
    disk = {"path": "/media/sautium/01DD7A027355D0B0", "name": "01DD7A027355D0B0", "kind": "disk", "label": None,
            "size_bytes": 15, "read_only": True}
    out = _disks(places=[disk, dict(disk, size_bytes=None), dict(disk, label="Elements")],
                 crumbs=[["/media/sautium/01DD7A027355D0B0/Music/Jazz", dict(disk)],
                         ["/media/sautium/01DD7A027355D0B0", dict(disk)],
                         ["/media/sautium/4A21-0000/Music", {"path": "/media/sautium/4A21-0000", "name": "4A21-0000",
                                                             "label": "Elements <b>"}],
                         ["/mnt/sautium-5678/Music", {"path": "/mnt/sautium-5678", "name": None, "label": "Old line"}],
                         ["/srv/music/Jazz", {"path": "/srv/music", "name": None, "label": None}],
                         ["/home/pi/Music/Jazz", None]])
    unnamed, sizeless, named = out["rows"]
    assert ">USB disk · 15 B<" in unnamed and ">USB disk<" in sizeless
    assert ">Elements <span" in named and "— 15 B" in named
    for row in (unnamed, sizeless):
        assert "01DD7A027355D0B0" not in row.replace('data-path="/media/sautium/01DD7A027355D0B0"', "")
    assert out["crumbs"] == ["USB disk › Music › Jazz", "USB disk", "Elements <b> › Music", "Old line › Music",
                             "/srv/music/Jazz", "/home/pi/Music/Jazz"]


def test_an_empty_folder_the_library_never_read_is_new_not_lost():
    """PI-NODE-2C F2: a folder named a moment ago with nothing in it was said
    as a root whose disk is not mounted."""
    folder = {"path": "/home/pi/New", "name": "/home/pi/New", "kind": "folder", "label": None, "size_bytes": None}
    new, lost, full = _disks(places=[dict(folder, empty=True, held=False), dict(folder, empty=True, held=True),
                                     dict(folder, empty=False, held=None)])["rows"]
    assert "Empty — nothing is in it yet." in new and "not mounted" not in new
    assert "Empty — its disk is not mounted, or the folder was removed." in lost
    assert "Empty" not in full


def test_the_sheets_foot_promises_only_what_the_sheet_shows():
    """It said "can read every disk plugged into this machine" under a row
    for a disk it could not read (PI-NODE-2C F13)."""
    assert "Sautium reads the disks listed here and writes to none of them." in SOURCE
    assert "can read every disk plugged into this machine" not in SOURCE


def test_a_place_of_the_library_says_so_in_the_sheet():
    disk = {"path": "/media/sautium/4A21", "name": "4A21", "kind": "disk", "label": "Elements",
            "size_bytes": 512, "read_only": True}
    taken, free = _disks(places=[dict(disk, in_library="Elements · Music"), dict(disk, in_library=None)])["rows"]
    assert "In your library." in taken and SAFE not in taken
    assert SAFE in free


# -- the notices of a folder out and of a disk plugged in (LIBRARY-FOLDERS-1 §3.2, Q9) ------------

REFUSED_FOLDER = _block("  const REFUSED_FOLDER = {", "\n  };\n")
NOTICES = r"""
'use strict';
const escapeHtml = s => String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;');
const fmtNum = n => String(n);
const NOTICE_COPY = {};
const added = [];
const addLibraryFolder = async path => { added.push(path); return null; };
const notices = { toast() {} };
%(copy)s
const out = %(items)s.map(noticeCopy);
out[3].action.run().then(() => console.log(JSON.stringify(out.map(c => ({ title: c.title, text: c.text,
  action: c.action ? c.action.label : null })).concat([{ added }]))));
"""


def test_a_folder_out_is_a_warning_with_its_albums_and_a_new_disk_offers_its_one_tap():
    items = [
        {"key": "library.folder_out.3", "data": {"name": "STICK <B> · Music", "albums": 9, "streams": True}},
        {"key": "library.folder_out.3", "data": {"name": "STICK B · Music", "albums": 1, "streams": False}},
        {"key": "library.folder_out.env", "data": {"name": "/music", "albums": 0, "streams": False}},
        {"key": "disk.new.4A21-0000", "data": {"path": "/media/sautium/4A21-0000", "label": "Archive <x>",
                                               "audio_files": 4812, "capped": False}},
        {"key": "library.folder_out.4", "data": {"name": "/srv/<music>", "albums": 2, "streams": False,
                                                 "refused": "Permission denied"}},
    ]
    copy = _block("  function noticeCopy(n, after = null) {", "\n  }\n")
    script = NOTICES % {"copy": REFUSED_FOLDER + copy, "items": json.dumps(items)}
    out = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    streams, waits, empty, disk, refused, added = json.loads(out.stdout)
    assert streams == {"title": "STICK &lt;B> · Music is not connected",
                       "text": 'Its <span class="num">9</span> albums stream until it is back.', "action": "Library"}
    assert waits["text"] == 'Its <span class="num">1</span> album cannot play until it is back.'
    assert empty["text"] == "Its music cannot play until it is back."
    assert disk == {"title": "A disk with music was plugged in",
                    "text": 'Archive &lt;x> holds <span class="num">4812</span> audio files.',
                    "action": "Add to library"}
    assert added == {"added": ["/media/sautium/4A21-0000"]}         # the one tap: the whole disk
    # there, and not to be read: nothing a reconnected disk would mend
    assert refused == {"title": "Sautium cannot read /srv/&lt;music>",
                       "text": "The system does not let it (Permission denied). "
                               'Its <span class="num">2</span> albums cannot play until it does.', "action": "Library"}


def test_every_removals_refusal_is_a_toast_as_the_yes_is():
    """Forget, a place's removal of its albums away and the Away row's: one
    planner, its refusal a toast."""
    handler = _block("const planRemoval = ", "\n    });")
    assert "notices.toast({ kind: 'error', key: 'library.prune', title," in handler
    assert "notifyDialog" not in handler
    for act, url in (("remove-away", "'/api/settings/library/away/remove', 'Albums away'"),
                     ("remove-elsewhere-away", "'/api/settings/library/elsewhere/away/remove', 'Albums away'"),
                     ("forget-elsewhere", "'/api/settings/library/elsewhere/forget', 'Forget'")):
        at = SOURCE.index(f"onAction('[data-action=\"{act}\"]',")
        assert f"planRemoval({url})" in SOURCE[at:at + 200], act
    assert "byFolder('[data-action=\"remove-folder-away\"]', 'away/remove', 'Albums away')" in SOURCE
    assert 'data-away-why hidden' in SOURCE


ROWS = r"""
'use strict';
const fmtNum = n => n.toLocaleString('en-US');
const escapeProfileHtml = s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;');
const fmtPathForDisplay = s => s.replace(/^\/music\//, '~/');
%(src)s
const text = html => html.replace(/<[^>]+>/g, '|').split('|').map(x => x.trim()).filter(Boolean);
const acts = html => [...html.matchAll(/data-action="([^"]+)"(?: data-folder-id="([^"]*)")?>([^<]*)</g)]
  .map(m => [m[1], m[2] === undefined ? null : m[2], m[3]]);
const flash = { id: 1, name: 'FLASH SG · Music', disk: true, connected: true, albums: 12, tracks: 140,
                forgettable: true, pullable: true, away_copies: 3 };
const wd = { id: 2, name: 'Black WD · Music', disk: true, connected: false, albums: 30, tracks: 310,
             forgettable: true, pullable: false, away_copies: 2 };
const home = { id: 3, name: '/music/Jazz', disk: false, connected: true, albums: 1, tracks: 9,
               forgettable: true, pullable: false, away_copies: 0 };
const env = Object.assign({}, home, { id: null, forgettable: false, away_copies: 1204 });
const out = {
  flash: acts(_folderRow(flash, true, { several: true, idle: true })),
  flashText: text(_folderRow(flash, true, { several: true, idle: true })),
  flashScanning: acts(_folderRow(flash, true, { several: true, idle: false })),
  alone: acts(_folderRow(Object.assign({}, flash, { away_copies: 1 }), true, { several: false })),
  aloneText: text(_folderRow(Object.assign({}, flash, { away_copies: 1 }), true, { several: false })),
  home: acts(_folderRow(home, true, { several: true })),
  homeText: text(_folderRow(home, true, { several: true })),
  env: acts(_folderRow(env, true, { several: true })),
  wd: acts(_folderRow(wd, false, { several: true })),
  elsewhere: acts(_elsewhereRow({ albums: 4, tracks: 40, away_copies: 1 })),
  elsewhereText: text(_elsewhereRow({ albums: 4, tracks: 40, away_copies: 1 })),
  elsewhereNone: acts(_elsewhereRow({ albums: 4, tracks: 40, away_copies: 0 })),
  elsewhereScanning: acts(_elsewhereRow({ albums: 4, tracks: 40, away_copies: 1 }, false)),
  mixed: [acts(_folderRow(Object.assign({}, flash, { away_copies: 2, away_files: 5 }), true)),
          text(_folderRow(Object.assign({}, flash, { away_copies: 2, away_files: 5 }), true)).filter(t => /^\d.* away$/.test(t)),
          acts(_folderRow(Object.assign({}, home, { away_files: 5 }), true)),
          acts(_elsewhereRow({ albums: 4, tracks: 40, away_copies: 0, away_files: 1 }))],
  now: [
    _awayNow({ folders: [Object.assign({}, home, { away_files: 5 }), wd], elsewhere: { away_copies: 1, away_files: 2 } }),
    _awayNow({ folders: [flash, wd], elsewhere: { away_copies: 1 } }),
    _awayNow({ folders: [flash, wd], elsewhere: null }),
    _awayNow({ folders: [wd], elsewhere: { away_copies: 1 } }),
    _awayNow({ folders: [Object.assign({}, flash, { away_copies: 0 }), home], elsewhere: { away_copies: 0 } }),
  ],
  all: [[4, 0], [1204, 0], [1, 0], [2, 5], [1, 6], [0, 5], [0, 1]].map(([copies, files]) => _removeAllLabel({ copies, files })),
};
console.log(JSON.stringify(out));
"""


def _rows():
    src = "\n".join([
        _block("  const _count = ", ";\n"),
        REFUSED_FOLDER,
        _block("  const SAFE_TO_PULL = ", ";\n"),
        AWAY_WORDS, _block("  const _holdsAway = ", ";\n"),
        _block("  const _awayLine = ", ";\n"),
        _block("  const _removeAwayLabel = ", ";\n"),
        _function("_folderRow(f, streams, { several = false, idle = true } = {})"),
        _function("_elsewhereRow(e, idle = true)"),
        _function("_awayNow(lib)"),
        _block("  const _removeAllLabel = ", ";\n"),
    ])
    out = subprocess.run([NODE, "-e", ROWS % {"src": src}], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_a_folders_row_offers_its_rescan_and_the_removal_of_its_albums_away():
    """FOLDER-AWAY-1, the owner's words: "3 albums away" under the counts;
    [Rescan] [Remove the 3 albums away] [Forget …], by use."""
    got = _rows()
    assert got["flash"] == [["rescan-folder", "1", "Rescan"],
                            ["remove-folder-away", "1", "Remove the 3 albums away"],
                            ["forget-folder", "1", "Forget this disk and its albums"]]
    assert "3 albums away" in got["flashText"]
    assert got["flashText"].index("12 albums · 140 tracks") < got["flashText"].index("3 albums away")
    # a scan runs: the folder's Rescan and removal wait for it, as the Away row's do
    assert got["flashScanning"] == [["forget-folder", "1", "Forget this disk and its albums"]]
    # the library's only folder: its Rescan is the library's; one album away is "the album"
    assert got["alone"] == [["remove-folder-away", "1", "Remove the album away"],
                            ["forget-folder", "1", "Forget this disk and its albums"]]
    assert "1 album away" in got["aloneText"]
    # none away: no line, no removal
    assert got["home"] == [["rescan-folder", "3", "Rescan"], ["forget-folder", "3", "Forget this folder and its albums"]]
    assert not any(line.endswith(" away") for line in got["homeText"])
    # a setup node's .env folder has no row id to name: nothing it would send
    assert got["env"] == []
    # a folder out keeps its buttons, disabled in place (paintLibraryFolders)
    assert [a[0] for a in got["wd"]] == ["rescan-folder", "remove-folder-away", "forget-folder"]


def test_elsewhere_offers_its_albums_away_before_forget_and_never_a_rescan():
    got = _rows()
    assert got["elsewhere"] == [["remove-elsewhere-away", None, "Remove the album away"],
                                ["forget-elsewhere", None, "Forget them"]]
    assert "1 album away" in got["elsewhereText"]
    assert got["elsewhereNone"] == got["elsewhereScanning"] == [["forget-elsewhere", None, "Forget them"]]


def test_the_away_rows_button_counts_what_can_go_now_where_two_places_can():
    """The owner's Q3: FLASH SG 3 + Elsewhere 1 + Black WD out 2 reads
    "Remove all 4 albums away" — what its question will count."""
    got = _rows()
    assert got["now"] == [{"places": 2, "copies": 1, "files": 7},       # files count as copies do
                          {"places": 2, "copies": 4, "files": 0},       # drawn: two places
                          {"places": 1, "copies": 3, "files": 0},       # one: its row's button alone
                          {"places": 1, "copies": 1, "files": 0},
                          {"places": 0, "copies": 0, "files": 0}]
    assert got["all"] == ["Remove all 4 albums away", "Remove all 1,204 albums away", "Remove the album away",
                          "Remove all 2 albums and 5 files away", "Remove the 1 album and 6 files away",
                          "Remove all 5 files away", "Remove the file away"]


def test_a_folder_says_its_files_away_beside_its_albums():
    """UNREAD-FILES-1: files a scan did not find while their album is here."""
    both, said, alone, elsewhere = _rows()["mixed"]
    assert said == ["2 albums and 5 files away"]
    assert ["remove-folder-away", "1", "Remove the 2 albums and 5 files away"] in both
    assert ["remove-folder-away", "3", "Remove the 5 files away"] in alone
    assert ["remove-elsewhere-away", None, "Remove the file away"] in elsewhere


PLAN_WORDS = r"""
'use strict';
const fmtNum = n => String(n);
const fmtPathForDisplay = s => s.replace(/^\/music\//, '~/');
%(src)s
const cases = %(cases)s;
console.log(JSON.stringify(cases.map(p => [_prunePlanTitle(p), _prunePlanMessage(p)])));
"""


def test_a_plan_of_one_place_names_it_in_the_questions_body():
    """Q4: the heading stays the library's; the body names the folder — a
    disk by its name, a folder by its path; Elsewhere's says where its
    albums come back."""
    src = "\n".join([_block("  const _count = ", ";\n"), _block("  const _listed = ", ";\n"),
                     _block("  const _planPlace = ", ";\n"),
                     _function("_prunePlanTitle(p)"), _function("_prunePlanMessage(p)")])
    cases = [
        {"kind": "away", "name": "FLASH SG · Music", "disk": True, "albums": 3, "copies": 0, "tracks": 0},
        {"kind": "away", "name": "/music/Jazz", "disk": False, "albums": 0, "copies": 1, "tracks": 2},
        {"kind": "away", "albums": 4, "copies": 0, "tracks": 0},
        {"kind": "away", "name": None, "elsewhere": True, "disk": False, "albums": 1, "copies": 0, "tracks": 0},
        {"kind": "rescan", "name": "FLASH SG · Music", "disk": True, "files": 2, "copies": 0, "away": 0,
         "tracks": 0, "albums": 0, "artists": 0},
        {"kind": "rescan", "files": 2, "copies": 0, "away": 0, "tracks": 0, "albums": 0, "artists": 0},
        {"kind": "rescan", "files": 0, "copies": 0, "uncut": 1, "away": 0, "tracks": 2, "albums": 1, "artists": 0},
        {"kind": "rescan", "files": 0, "copies": 0, "uncut": 3, "away": 0, "tracks": 0, "albums": 0, "artists": 0},
        {"kind": "away", "albums": 2, "copies": 0, "tracks": 1, "files_away": 5},
        {"kind": "away", "name": "/music/Jazz", "disk": False, "albums": 0, "copies": 0, "tracks": 0, "files_away": 5},
        {"kind": "away", "name": None, "elsewhere": True, "disk": False, "albums": 0, "copies": 0, "tracks": 0,
         "files_away": 1},
    ]
    out = subprocess.run([NODE, "-e", PLAN_WORDS % {"src": src, "cases": json.dumps(cases)}],
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    assert [t for t, _m in got[:4]] == ["Remove albums that are away?"] * 4
    assert got[0][1] == ("The files of these albums were not found in FLASH SG · Music at the last scan. "
                         "If you remove them, your library loses 3 albums. Nothing on your disks is deleted. "
                         "Tracks you have played or analysed stay, without their album. If a drive or a folder is only disconnected, keep them and reconnect it first — "
                         "they come back by themselves at the next scan.")
    assert got[1][1].startswith("The files of these albums were not found in ~/Jazz at the last scan. "
                                "If you remove them, your library loses 1 album copy (its album stays) and 2 tracks")
    assert got[2][1].startswith("The files of these albums were not found at the last scan. If you remove them, your "
                                "library loses 4 albums. Nothing on your disks is deleted.")
    assert got[3][1] == ("These albums are from a folder no longer in your library, and their files were not "
                         "found at the last scan. If you remove them, your library loses 1 album. Nothing on "
                         "your disks is deleted. Tracks you have played or analysed stay, without their album. If their folder is only disconnected, keep them "
                         "and add it again — they come back at its first scan.")
    assert got[4][1].startswith("Rescan did not find 2 files in FLASH SG · Music.")
    assert got[5][1].startswith("Rescan did not find 2 files in your music folder.")
    # an image whose cue sheet names no track any more (SCAN-LEFT-1): its file is there
    assert got[6] == ["Remove tracks their cue sheet no longer names?",
                      "The cue sheet of 1 audio file names no tracks any more. Its tracks would leave your library, "
                      "and the file would come back as one track. If the sheet is damaged, keep everything and put a "
                      "good copy in its place. Removing them also deletes 2 tracks with no analysis and no listens and 1 album that "
                      "nothing else holds. Tracks you have played or analysed stay."]
    assert got[7][1].startswith("The cue sheets of 3 audio files name no tracks any more. Their tracks would leave "
                                "your library, and each file would come back as one track. If the sheet")
    # files away while their album is here, beside albums away and alone
    assert got[8][0] == "Remove what is away?" and got[8][1].startswith(
        "The files of these albums, and files of others, were not found at the last scan. If you remove them, your "
        "library loses 2 albums, 5 files of albums that stay and 1 track with no analysis and no listens that nothing "
        "else holds. Nothing on your disks is deleted. Tracks you have played or analysed stay, without their album.")
    assert got[9][0] == "Remove files that are away?" and got[9][1].startswith(
        "These files were not found in ~/Jazz at the last scan. If you remove them, your library loses 5 files of "
        "albums that stay. Nothing on your disks is deleted. Tracks you have played or analysed stay. If a drive")
    assert got[10][1].startswith("These files are from a folder no longer in your library, and were not found at the "
                                 "last scan. If you remove them, your library loses 1 file of an album that stays. "
                                 "Nothing on your disks is deleted.")


LEFT_OUT = r"""
'use strict';
const escapeHtml = s => String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/"/g, '&quot;');
const fmtNum = String, PROFILE_ICONS = { chev: '' }, NOTICE_COPY = {}, went = [];
const navigate = hash => went.push(hash);
%(src)s
const copy = NOTICE_COPY['library.left_out'];
const toast = (files, fresh, after = '1') => { const c = copy({ data: { files, news: Array.isArray(fresh) ? Object.fromEntries(fresh) : { 1: {}, 2: fresh } } }, after); c.action.run(); return [c.title, c.text.replace(/<[^>]+>/g, '')]; };
const out = { toasts: [
  toast({ no_title: 253, unreadable: 31 }, { no_title: 253, unreadable: 31 }),
  toast({ no_title: 253, format: 1 }, { format: 1 }),
  toast({ no_title: 1 }, { no_title: 1 }),
  toast({ no_title: 7, name: 1 }, {}),
  toast({ no_title: 5, too_long: 1, unreadable: 20, sheet: 2, format: 3 }, { no_title: 5, too_long: 1, unreadable: 20, sheet: 2, format: 3 }),
  toast({ no_title: 2, sheet: 2, failed: 1 }, { no_title: 2, sheet: 2, failed: 1 }),
  toast({ no_title: 9 }, [['1', { no_title: 2 }], ['2', { no_title: 4 }], ['3', { no_title: 3 }]]),
  toast({ no_title: 9 }, [['1', { no_title: 2 }], ['2', { no_title: 7 }]], null),
  toast({ no_title: 90 }, [['5', { no_title: 2 }], ['6', { no_title: 7 }]], '4'),
  toast({ folder_closed: 1 }, { folder_closed: 1 }),
  toast({ folder_closed: 1, folder_link: 2, no_title: 3 }, { folder_closed: 1, folder_link: 2, no_title: 3 }),
  toast({ folder_link: 2, no_title: 3 }, { folder_link: 1, no_title: 1 }),
], ways: [false, true].map(steps => { console.steps = steps; return LEFT_OUT.folder_closed.why; })
, went, row: leftOutWords({ no_title: 5, too_long: 1, unreadable: 20, sheet: 2 }).replace(/<[^>]+>/g, '') };

let held = { since: 'a' }, asked = 0, answer = null, moved = null;
const drawn = [], open = [];
const notices = { get: () => held };
const window = { addEventListener: (_e, fn) => { moved = fn; }, removeEventListener() {} };
const body = { querySelectorAll: () => open.map(folder => ({ dataset: { folder } })) };
const sectionFrame = () => body, paintBody = (_b, html) => drawn.push(html);
const sectionSubs = () => ({ aborted: false, add() {}, live: fn => fn });
let word = null;
const libraryWake = { on: fn => { word = fn; } };
const fetch = async () => { asked++; return { ok: answer !== null, json: async () => answer }; };
const folder = (place, folder, files, names) => ({ place, folder, files, names });
(async () => {
  answer = { reasons: [
    { reason: 'no_title', files: 260, more_folders: 2, folders: [
      folder('Music', 'A <b>/CD 1', 250, ['01 "x".flac', '02.flac']), folder('Music', '', 1, ['loose.flac'])] },
    { reason: 'sheet', files: 1, empty: %(empty)s, more_folders: 0, folders: [folder('STICK', 'Live', 1, ['image.cue'])] }] };
  await renderFilesNotAdded({});
  await moved();                                   // a snapshot with the same notice: nothing is read
  out.readOnce = asked;
  open.push(JSON.stringify(['no_title', 'Music', '']));
  held = { since: 'b' }; answer.reasons[0].files = 261;
  await moved();
  held = null; answer = { reasons: [] };
  await moved();
  held = { since: 'c' }; answer = null;
  await moved();
  out.pages = drawn.splice(0).map(html => html.replace(/\s+/g, ' '));

  // Files not analysed: read again at the Library's word, drawn only where it says something new
  answer = { reasons: [
    { reason: 'gone', files: 5, empty: false, more_folders: 0, folders: [folder('Music', 'A/LP', 5, ['01 old.flac'])] },
    { reason: 'too_short', files: 1, empty: false, more_folders: 0, folders: [folder('Music', 'A/LP', 1, ['gap.flac'])] }] };
  await renderFilesNotAnalysed({});
  asked = 0;
  await word();
  out.sameDrawnOnce = drawn.length;
  const two = [word(), word(), word()];                 // words while a read is out: one more read, not three
  answer = { reasons: [] };
  await Promise.all(two);
  out.reads = asked;
  out.notAnalysed = drawn.map(html => html.replace(/\s+/g, ' '));
  console.log(JSON.stringify(out));
})();
"""


@pytest.mark.parametrize("empty", ["true", "false"])
def test_the_files_a_scan_did_not_add_are_counted_in_one_toast_and_listed_on_a_page(empty):
    """SCAN-LEFT-1: the toast counts what is new and opens the page; the page
    names the reason once and each folder's files, whatever a name holds.
    The look and the words: approved by the owner 2026-12-23."""
    src = "\n".join([REASONS, _block("  const LEFT_OUT_EMPTY_SHEET = ", ";\n"),
                     _block("  NOTICE_COPY['library.left_out'] = ", "\n  };\n"),
                     _function("settingsGroup({ label = '', rows = '', card = '', line = '', buttons = '', extra = '', "
                               "attrs = '', cardAttrs = '' } = {})"),
                     _function("filesByReason(root, page)"), _async("renderFilesNotAdded(root)"),
                     _async("renderFilesNotAnalysed(root)")])
    out = subprocess.run([NODE, "-e", LEFT_OUT % {"src": src, "empty": empty}], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    assert got["toasts"] == [
        ["284 files were not added", "253 have no title tag, 31 could not be read."],
        ["1 more file was not added", "1 is in a format Sautium does not read."],
        ["1 file was not added", "1 has no title tag."],
        ["8 files were not added", "7 have no title tag, 1 has a name in an unknown encoding."],
        ["31 files were not added", "20 could not be read, 5 have no title tag, 6 for other reasons."],
        ["5 files were not added", "2 have no title tag, 2 are cue sheets that could not be read, 1 for another reason."],
        ["7 more files were not added", "7 have no title tag."],       # of two bursts, after what was told
        ["9 files were not added", "9 have no title tag."],            # nothing was told yet
        ["90 files were not added", "90 have no title tag."],          # told longer ago than the notice carries
        ["1 folder was not scanned", "1 folder is closed to Sautium."],
        ["3 files were not added, 3 folders were not scanned",
         "3 have no title tag, 2 folders are links, 1 for another reason."],
        ["1 more file was not added, 1 folder was not scanned", "1 folder is a link, 1 has no title tag."]]
    refused = "The system does not let Sautium read it, so nothing in it was scanned. "
    assert got["ways"] == [
        refused + "Allow Sautium to read the folder, then scan again.",
        refused + "On the machine, this command shows the step that lets Sautium in; then scan again: "
                  "<b>./sautium --steps</b>"]
    assert got["row"] == ("5 have no title tag, 1 has a title or an artist that is too long, 20 could not be read, "
                          "2 are cue sheets that could not be read")
    assert set(got["went"]) == {"more/files-not-added"}

    assert got["readOnce"] == 1
    first, again, none, refused = got["pages"]
    assert "No title tag · 260" in first and "and 2 more folders" in first
    # two places hold some: a folder is said with its place, and a place's own files by its name
    assert "Music › A &lt;b>/CD 1" in first and "STICK › Live" in first and "<b>" not in first
    assert "<li>01 &quot;x&quot;.flac</li><li>02.flac</li><li>and 248 more</li>" in first
    assert "A cue sheet could not be read · 1" in first
    assert first.count("Copy the sheet again from where you got it.") == 1
    assert first.count("Rescan asks about a sheet that opens and names no track.") == (empty == "true")
    assert " open>" not in first and again.count(" open>") == 1       # the folder a person opened stays open
    assert "Every music file the scans found is in your library." in none
    assert "Could not load the list." in refused

    listed, none = got["notAnalysed"]
    assert (got["sameDrawnOnce"], got["reads"]) == (1, 3)
    assert "Not found · 5" in listed and "remove it on the Library page" in listed and "<li>01 old.flac</li>" in listed
    assert "Shorter than 10 seconds · 1" in listed and "Nothing is wrong with the file." in listed
    assert "Every file here is analysed, or will be." in none


def test_the_reasons_no_analysis_is_made_are_the_ones_the_node_gives():
    sys.path.insert(0, str(REPO_ROOT / "backend"))
    pytest.importorskip("psycopg2")
    import not_analysed
    assert re.findall(r"^    (\w+): \{ label:", _block("  const NOT_ANALYSED = {", "\n  };\n"), re.M) \
        == list(not_analysed.REASONS)


def test_the_formats_the_page_says_are_the_ones_the_scan_takes():
    sys.path.insert(0, str(REPO_ROOT / "backend"))
    pytest.importorskip("mutagen")
    from scanner import AUDIO_EXTENSIONS, audio_format
    said = re.search(r"'Sautium reads (.*?)\. '", SOURCE).group(1)
    named = {{"WavPack": "WV", "Ogg Vorbis": "OGG"}.get(x, x) for x in re.split(r", | and ", said)}
    assert named == {audio_format(suffix) for suffix in AUDIO_EXTENSIONS}
    import left_out
    assert set(re.findall(r"^    (\w+): \{ label:", SOURCE[SOURCE.index("  const LEFT_OUT = {"):], re.M)[:12]) \
        == set(left_out._SAID)


ASK = r"""
'use strict';
const escapeProfileHtml = s => String(s);
const _prunePlansAsked = new Set();
let _prunePlanOpen = false;
const _prunePlanTitle = p => 't', _prunePlanMessage = p => 'm';
const parseHash = () => 'home', render = () => {};
const toasts = [];
const notices = { toast: t => toasts.push(t) };
%(title)s
let confirms = 0;
const window = { confirmDestructive: async () => { confirms += 1; return true; } };
%(sent)s
const atSend = [];
let answer = { ok: true, status: 200 };
const fetch = async url => { atSend.push([..._pruneYesSent.keys()]);
                             return Object.assign({ json: async () => ({ detail: 'refused here' }) }, answer); };
%(ask)s
%(say)s
(async () => {
  await _askPrunePlan({ id: 'p1', kind: 'away' });
  // the run ends refused; the snapshot is read twice (two wakes), and once by a tab that never asked
  _sayPruneRefused({ running: false, result: { plan_id: 'p1', prune: { pruned: 0, refused: 'Not connected.' } } });
  _sayPruneRefused({ running: false, result: { plan_id: 'p1', prune: { pruned: 0, refused: 'Not connected.' } } });
  _sayPruneRefused({ running: false, result: { plan_id: 'p9', prune: { pruned: 0, refused: 'Not connected.' } } });
  // a yes the node takes and runs to the end: nothing to say, nothing kept
  await _askPrunePlan({ id: 'p2', kind: 'rescan' });
  _sayPruneRefused({ running: false, result: { plan_id: 'p2', prune: { pruned: 3 } } });
  // a yes refused at the route: its own toast, nothing kept for the run
  answer = { ok: false, status: 409 };
  await _askPrunePlan({ id: 'p3', kind: 'rescan' });
  // its folders out: a waiting question is not asked (its yes would only be refused) — asked once one is back
  answer = { ok: true, status: 200 };
  const before = confirms;
  await _askPrunePlan({ id: 'p4', kind: 'away', waits: true });
  await _askPrunePlan({ id: 'p4', kind: 'away', waits: true });
  const whileOut = confirms - before;
  await _askPrunePlan({ id: 'p4', kind: 'away', waits: false });   // the snapshot a folder's return sends
  console.log(JSON.stringify({ atSend, toasts, kept: [..._pruneYesSent.keys()], whileOut,
                               afterBack: confirms - before }));
})();
"""


def test_a_removal_refused_when_it_looked_is_said_once_to_the_tab_that_said_yes():
    ask = _async("_askPrunePlan(plan)")
    sent = _block("  const _pruneYesSent = ", ";")
    script = ASK % {"sent": sent, "ask": ask, "say": _function("_sayPruneRefused(scan)"),
                    "title": _block("  const _planTitle = ", ";\n")}
    out = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    assert got["atSend"] == [["p1"], ["p2"], ["p3"], ["p4"]]       # known before the run can end
    assert got["toasts"] == [
        {"kind": "error", "key": "library.prune", "title": "Albums away", "text": "Not connected."},
        {"kind": "error", "key": "library.prune", "title": "Rescan", "text": "refused here"}]
    assert got["kept"] == ["p4"]
    assert got["whileOut"] == 0 and got["afterBack"] == 1          # PI-NODE-2E Q6: waits, asked when back


AWAY = r"""
'use strict';
const fmtNum = n => String(n);
const _count = (n, one, many) => `${fmtNum(n)} ${n === 1 ? one : many}`;
%(away)s
console.log(JSON.stringify(%(cases)s.map(_awayCount)));
"""


def test_the_away_count_says_the_copies_and_the_albums_no_other_copy_holds():
    cases = [{"copies": 27, "albums": 18}, {"copies": 1, "albums": 1}, {"copies": 3, "albums": 0, "files": 0},
             {"copies": 3, "albums": 2, "files": 5}, {"copies": 0, "albums": 0, "files": 5}]
    script = AWAY % {"away": AWAY_WORDS, "cases": json.dumps(cases)}
    out = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == ["27 copies away — 18 albums have no other copy",
                                      "1 copy away — 1 album has no other copy",
                                      "3 copies away — each album has another copy",
                                      "3 copies and 5 files away — 2 albums have no other copy", "5 files away"]


WAITING = r"""
'use strict';
%(num)s
%(needs)s
%(line)s
console.log(JSON.stringify(%(cases)s.map(w => _memoryWaitLine(w))));
"""


def test_the_tracks_that_wait_for_memory_are_said_with_what_they_need():
    """H1 of PRECHECK-1: Analyse library left ordinary songs behind and the
    screen went back to its button without a word."""
    cases = [{"tracks": 3400, "needs_gb": [1.8, 3.9], "free_gb": 1.2},
             {"tracks": 1, "needs_gb": [3.9, 3.9], "free_gb": 1.8}, None]
    script = WAITING % {"num": _function("fmtNum(n)"), "needs": _function("_memoryNeeds(w)"),
                        "line": _function("_memoryWaitLine(w)"), "cases": json.dumps(cases)}
    out = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == [
        "3\u00a0400 tracks wait for free memory: their analysis needs 1.8 to 3.9 GB, and 1.2 GB is free now. "
        "Free some, then tap Analyse library.",
        "1 track waits for free memory: its analysis needs 3.9 GB, and 1.8 GB is free now. "
        "Free some, then tap Analyse library.", ""]
    assert "_memoryWaitLine(lib.memory_wait)" in SOURCE


AGAIN = r"""
'use strict';
%(num)s
%(again)s
console.log(JSON.stringify(%(cases)s.map(([n, local]) => _analyseAgainLine(n, local))));
"""

HERE = (" will be analysed again on this machine: {its} analysis came from a different file of the same track. "
        "It runs in the background.")
ELSEWHERE = (" made from a different file of the same track. This node does not analyse music: an analysis of your "
             "own files can come only from other Sautium nodes.")


def test_the_again_line_promises_an_analysis_here_only_on_a_node_that_makes_one():
    """B-488, the owner's words of 2026-12-17: a node that analyses
    (local_analysis) says the tracks will be analysed again on it; Nano, or a
    node whose AI models are off, says an analysis of its files can come only
    from other nodes. One track and many on each; none, no line."""
    cases = [[8, True], [1, True], [13685, True], [8, False], [1, False], [13685, False], [0, True], [0, False]]
    script = AGAIN % {"num": _function("fmtNum(n)"), "again": _function("_analyseAgainLine(n, localAnalysis)"),
                      "cases": json.dumps(cases)}
    out = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == [
        "8 tracks" + HERE.format(its="their"),
        "1 track" + HERE.format(its="its"),
        "13\u00a0685 tracks" + HERE.format(its="their"),
        "8 tracks have an analysis" + ELSEWHERE,
        "1 track has an analysis" + ELSEWHERE,
        "13\u00a0685 tracks have an analysis" + ELSEWHERE,
        "", ""]


REREAD = r"""
'use strict';
%(num)s
%(shown)s
%(line)s
console.log(JSON.stringify(%(cases)s.map(([r, local]) => [_rereadShown(r, local), _rereadLine(r)])));
"""


def test_the_reread_row_is_there_while_a_track_is_left_and_says_what_it_does():
    """KEY-TEMPO-2: the switch has its place while this machine analyses and
    a track read by an earlier version is left, or while it reads; its line
    says how far it is and why it waits. (The words wait for the owner's yes.)"""
    r = {"on": False, "tracks": 0, "running": False, "stopping": False, "done": 0, "total": 0, "waiting": 0,
         "line": None}
    cases = [[{**r}, True], [{**r, "tracks": 37707}, False], [{**r, "tracks": 1}, True],
             [{**r, "on": True, "running": True, "tracks": 90, "done": 1234, "total": 37707, "waiting": 1,
               "line": "Waiting while HQPlayer plays"}, True],
             [{**r, "running": True, "stopping": True, "tracks": 90}, True],
             [{**r, "on": True, "tracks": 2, "waiting": 2}, True], [None, True],
             [{**r, "on": True, "tracks": 1, "waiting": 1}, True], [{**r, "tracks": 2, "waiting": 2}, True]]
    script = REREAD % {"num": _function("fmtNum(n)"), "line": _function("_rereadLine(r)"),
                       "shown": _block("  const _rereadShown = ", ";\n"), "cases": json.dumps(cases)}
    out = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    assert [shown for shown, _ in got] == [False, False, True, True, True, True, False, True, True]
    assert got[2][1] == ("1 track has the key and tempo an earlier version read: the key was wrong more often, the "
                         "tempo less exact. On: this machine reads its file again in the background, never while "
                         "HQPlayer plays.")
    assert got[3][1] == ("1\u00a0234 of 37\u00a0707 tracks read again. 1 track is left for later. "
                         "Waiting while HQPlayer plays")
    assert got[4][1] == "Finishing the tracks under way…"
    assert got[5][1] == ("2 tracks wait: their files could not be opened, or there was too little free memory. "
                         "Sautium tries them again when your library changes or when it starts.")
    assert got[7][1] == ("1 track waits: its file could not be opened, or there was too little free memory. "
                         "Sautium tries it again when your library changes or when it starts.")
    assert "later" not in got[8][1] and "tries" not in got[8][1]        # off: nothing is tried by itself


def test_the_screen_and_its_wake_choose_the_again_line_by_the_nodes_kind():
    """The screen drawn and the line written again at a wake both name what
    the node is, from the answer they were given."""
    kind = "!!(lib.local_analysis || lib.models_coming)"        # it analyses, or will once its models are in
    assert re.search(r"const localAnalysis\s*=\s*" + re.escape(kind) + ";", SOURCE)
    assert f"_analyseAgainLine(lib.analyse_again, {kind})" in SOURCE
    assert "_analyseAgainLine(lib.analyse_again, localAnalysis)" in SOURCE
    assert SOURCE.count("_analyseAgainLine(") == 3


QUIET_LINK = r"""
'use strict';
const escapeProfileHtml = s => String(s), noticeState = () => '';
const drawn = enrich => {
  const lib = { enrich }, analysisAvailable = true, enrichRunning = true, enrichCancelling = !!enrich.cancel_requested;
%(actions)s
  const at = enrichActions.match(/<div class="action-progress" data-enrich-quiet ([^>]*)>(.*?)<\/div>/);
  return at && [at[1].trim() !== 'hidden', at[2].replace(/<[^>]+>/g, '')];
};
const woken = enrich => {
  const lib = { enrich }, enrichProgress = enrich.progress, line = { hidden: null };
  const root = { querySelector: sel => sel === '[data-enrich-quiet]' ? line : null };
%(wake)s
  return !line.hidden;
};
const waits = { progress: 'Waits for the quiet hours to end at 08:00', quiet: true };
const works = { progress: 'Sonic pass: 3 / 40', quiet: false };
console.log(JSON.stringify([drawn(waits), drawn(works)[0], drawn({ ...waits, cancel_requested: true })[0],
                            woken(waits), woken(works)]));
"""


def test_an_analysis_that_waits_for_the_quiet_hours_says_where_they_are_changed():
    """Analyse library pressed at night waits for the morning: under the line
    that says so stands the way to the hours, drawn or come with a wake, and
    it goes with the wait."""
    script = QUIET_LINK % {"actions": _block("    const enrichActions = ", "\n    `;\n"),
                           "wake": _block("      const enrichLine = ", "enrichQuiet.hidden = !lib.enrich.quiet;\n")}
    out = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == [[True, "Change these hours in This machine › Quiet hours."], False, False,
                                      True, False]
    assert "onAction('[data-action=\"go-quiet\"]', () => navigate('more/machine'));" in SOURCE
