"""backend/static/app-shell.js's HQPlayer screen under Node (HQP-WORDS-S):
the "Profile" row from the status's `configuration` — drawn hidden while
HQPlayer names none, kept in place by each status, left as it is by a
disconnected one — and the Library block's scan line, by the HQPlayer's
product. app-shell.js's own functions, run as written; skipped where Node is
not."""

import json
import shutil
import subprocess

import pytest

from tests.conftest import REPO_ROOT
from tests.test_console_command import console_command_js

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")

SOURCE = (REPO_ROOT / "backend" / "static" / "app-shell.js").read_text(encoding="utf-8")


def _function(head: str) -> str:
    start = SOURCE.index(f"\n  function {head} {{\n") + 1
    return SOURCE[start:SOURCE.index("\n  }\n", start) + len("\n  }")]


def _const(name: str) -> str:
    start = SOURCE.index(f"\n  const {name} = ") + 1
    return SOURCE[start:SOURCE.index(";\n", start) + 1]


def _run(driver: str):
    proc = subprocess.run([NODE, "-e", driver], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


PROFILE_DRIVER = r"""
'use strict';
%(escape)s
%(row)s
%(update)s
// One row on the page, as the screen draws it; its value and `hidden` are
// all the update touches
const value = { textContent: '' };
const row = { hidden: true, querySelector: () => value };
const document = { querySelector: () => row };
const read = () => ({ hidden: row.hidden, value: value.textContent });
const out = {};
out.none = hqpProfileRow({ state: 'stopped' });
out.named = hqpProfileRow({ state: 'playing', configuration: 'Room <A>' });
out.offline = hqpProfileRow(false);
updateHqpProfile({ state: 'playing', configuration: 'Desk' });
out.shown = read();
updateHqpProfile({ state: 'disconnected' });
out.disconnected = read();
updateHqpProfile({ state: 'stopped' });
out.gone = read();
process.stdout.write(JSON.stringify(out));
"""


def test_the_profile_row_says_hqplayers_active_configuration_and_follows_the_status():
    out = _run(PROFILE_DRIVER % {"escape": _function("escapeHtml(s)"),
                                 "row": _function("hqpProfileRow(status)"),
                                 "update": _function("updateHqpProfile(status)")})
    assert "data-hqp-profile hidden" in out["none"] and "data-hqp-profile hidden" in out["offline"]
    assert "data-hqp-profile>" in out["named"]
    assert '<span class="hqp-row-label">Profile</span>' in out["named"]
    assert '<span class="hqp-row-value">Room &lt;A&gt;</span>' in out["named"]
    assert out["shown"] == {"hidden": False, "value": "Desk"}
    assert out["disconnected"] == out["shown"]          # the screen says offline; the row waits
    assert out["gone"] == {"hidden": True, "value": ""}


def test_the_library_block_says_where_hqplayer_scans_before_a_sync():
    out = _run("'use strict';\n" + _const("_hqpLibScanHint") + """
process.stdout.write(JSON.stringify([
  _hqpLibScanHint(true), _hqpLibScanHint(false), _hqpLibScanHint(undefined)]));""")
    assert out == ["Added music? Scan in HQPlayer's web interface first, then Sync library.",
                   "Added music? Scan in HQPlayer first, then Sync library.",
                   "Added music? Scan in HQPlayer first, then Sync library."]


DIAG_DRIVER = r"""
'use strict';
%(escape)s
%(consts)s
let hqpDiagAllOpen = false;
%(block)s
const a = (id, code, title) => ({ id, started: '2026-11-22T10:00:00Z', artist: 'A', title: 'T' + id,
                                  intent: 'play', verdict: { code, title } });
process.stdout.write(JSON.stringify({
  failed: hqpDiagnosticsBlock({ attempts: [a(3, 'played', 'Played'), a(2, 'refused_rate', 'Refused'),
                                           a(1, 'interrupted', 'Stopped')], log_source: { kind: 'local' } }),
  played: hqpDiagnosticsBlock({ attempts: [a(2, 'played', 'Played'), a(1, 'interrupted', 'Stopped')],
                                log_source: { kind: 'local' } }),
  none: hqpDiagnosticsBlock({ attempts: [], log_source: { kind: 'none' } }),
}));
"""


def test_diagnostics_lists_the_plays_that_did_not_play_and_folds_the_rest():
    """B-125: the block's rows are the attempts that did not play; with none,
    one line; every attempt folded under one quiet "All plays" link."""
    consts = "\n".join(_const(n) for n in ("HQP_INTENTS", "HQP_LOG_SOURCES", "HQP_CHEVRON", "fmtClock"))
    out = _run(DIAG_DRIVER % {"escape": _function("escapeHtml(s)"), "consts": consts,
                              "block": _function("hqpDiagnosticsBlock(d)")})
    head, _, folded = out["failed"].partition('<details class="hqp-diag-all">')
    assert head.count('data-attempt=') == 1 and 'data-attempt="2"' in head
    assert folded.count('data-attempt=') == 3 and "<summary>All plays ›</summary>" in folded
    head, _, folded = out["played"].partition('<details class="hqp-diag-all">')
    assert 'data-attempt=' not in head
    assert "Every play since the node started reached HQPlayer." in head
    assert folded.count('data-attempt=') == 2
    assert "hqp-diag-all" not in out["none"]
    assert "none yet since the node started" in out["none"]


MARK_DRIVER = r"""
'use strict';
%(escape)s
%(range)s
const fmtRateLabel = (hz) => (hz / 1000) + ' kHz';
%(mark)s
process.stdout.write(JSON.stringify({
  swung: hqpHeadroomMark({ class: 'ok', speed: 21.29, n: 1, settled: true, lo: 21.0, hi: 33.46 }),
  steady: hqpHeadroomMark({ class: 'ok', speed: 10.49, n: 1, settled: true, lo: 10.41, hi: 10.6 }),
  near: hqpHeadroomMark({ class: 'tight', speed: 1.28, n: 1, settled: false, lo: 1.08, hi: 1.71 }),
  implied: hqpHeadroomMark({ class: 'no', speed: null, n: 0, settled: true, implied_from: 352800 }),
}));
"""


def test_a_mark_shows_its_range_where_the_readings_swung_and_a_word_where_a_neighbour_answered():
    out = _run(MARK_DRIVER % {"escape": _function("escapeHtml(s)"),
                              "range": _function("hqpSpeedRange(lo, hi)"),
                              "mark": _function("hqpHeadroomMark(entry, { onlyShort = false } = {})")})
    assert out["swung"].endswith("21–33×</span>")
    assert out["steady"].endswith("10.5×</span>")
    assert out["near"].endswith("~1.1–1.7×</span>")
    assert "too slow</span>" in out["implied"] and "slower than at 352.8 kHz" in out["implied"]


SLOTS_DRIVER = r"""
'use strict';
%(set)s
%(hint)s
%(slots)s
%(heard)s
const filters = [{ index: 0, name: 'poly-sinc-gauss-long' }, { index: 2, name: 'sinc-M' }];
const shown = (out) => ({ rows: out.rows.map(r => [r.slot, r.label, r.filter && r.filter.name, r.hint, r.badge]) });
process.stdout.write(JSON.stringify({
  apart: shown(hqpFilterSlots({ slots_reported: true, filter1x: 0, filterNx: 2 }, filters,
                              { slot: '1x', by: 'playing' }, 'PCM filter')),
  alike: shown(hqpFilterSlots({ slots_reported: true, filter1x: 2, filterNx: 2 }, filters,
                              { slot: 'nx', by: 'next' }, 'SDM filter')),
  idle: shown(hqpFilterSlots({ slots_reported: true, filter1x: -1, filterNx: 2 }, filters, null, 'PCM filter')),
  five: shown(hqpFilterSlots({ slots_reported: false, filter1x: 2, filterNx: 2 }, filters, null, 'PCM filter')),
  heard: [hqpHeardKey(undefined), hqpHeardKey({ state: 'disconnected', track_id: 't1' }),
          hqpHeardKey({ state: 'playing', track_id: 't1', track_index: 1, src_rate: 44100 }),
          hqpHeardKey({ state: 'paused', track_id: 't2', track_index: 2, src_rate: 44100 }),
          hqpHeardKey({ state: 'playing', track_id: 't3', track_index: 3 }),
          hqpHeardKey({ state: 'playing', track_id: null, track_index: 0, src_rate: 96000 }),
          hqpHeardKey({ state: 'stopped', track_id: 't1', track_index: 1, media_file_id: 55,
                        playlist_version: 5 })],
}));
"""


def test_the_filter_rows_are_hqplayers_two_slots():
    """B-264 as the owner drew it (EVENING-FIX-1 §3.3, §3.5): both rows
    wherever HQPlayer reports its slots, each with its hint line, the one in
    use badged "playing" or "next" (the favourites are in each slot's picker
    alone since B-305). An HQPlayer that reports no slots has one row, "Filter". The slot in use
    is read again when the rate HQPlayer decodes moves — another track of
    the same rate, or paused, keeps its slot; a play whose rate is not said
    yet moves nothing; another controller's track is read by its rate —
    and, stopped, when the slot the queue rests on or its file changes."""
    out = _run(SLOTS_DRIVER % {"set": _function("hqpFilterSet(st, filters)"),
                               "hint": _const("HQP_SLOT_HINT"),
                               "slots": _function("hqpFilterSlots(st, filters, inUse, slotWord)"),
                               "heard": _function("hqpHeardKey(st)")})
    assert out["apart"] == {
        "rows": [["1x", "PCM filter · 1x", "poly-sinc-gauss-long", "44.1 and 48 kHz sources", "playing"],
                 ["nx", "PCM filter · Nx", "sinc-M", "88.2 kHz and above", ""]]}
    assert out["alike"]["rows"][0][1:] == ["SDM filter · 1x", "sinc-M", "44.1 and 48 kHz sources", ""]
    assert out["alike"]["rows"][1][4] == "next"
    assert out["idle"] == {
        "rows": [["1x", "PCM filter · 1x", None, "44.1 and 48 kHz sources", ""],
                 ["nx", "PCM filter · Nx", "sinc-M", "88.2 kHz and above", ""]]}
    assert out["five"] == {"rows": [["both", "Filter", "sinc-M", "", ""]]}
    assert out["heard"] == [None, None, "on 44100", "on 44100", None, "on 96000", "off 1 55 t1"]


HERE_INTRO_DRIVER = r"""
'use strict';
const escapeHtml = (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
  .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
const copyButtonHtml = (attr, label) => `<button ${attr}>${label}</button>`;
const hqpHereWaits = () => false;
const hqpHereState = () => null;
const HQP_HERE_WORDS = {}, HQP_CHEVRON = '>';
const window = { Sautium: {} };
%(console)s
window.Sautium.consoleCommand = consoleCommand;
%(html)s
%(link)s
%(here)s
const said = { agent: true, here: true, controllable: false, host: {}, requests: {} };
const out = { unknown: hqpHereHtml(said, {}), none: hqpHereHtml({ agent: false, here: true }, {}) };
window.Sautium.console = { kind: 'agent', folder: '/home/u/sautium' };
out.known = hqpHereHtml(said, {});
process.stdout.write(JSON.stringify(out));
"""


def test_before_the_setup_the_intro_says_what_it_gives_where_and_as_whom():
    """B-305 item 2: before `./sautium hqplayer` the block says start and
    stop, and HQPlayer's own settings — its start settings among them —
    and where to run the command and as whom (the design session's level-C
    draft, HQP-HERE-2 § 0.5). Where: the folder the host agent said, in
    the command to copy (B-303); before it says one, in words."""
    out = _run(HERE_INTRO_DRIVER % {"console": console_command_js(), "html": _function("consoleCommandHtml(args)"),
                                    "link": _function("hqpHereLinkRow(said)"),
                                    "here": _function("hqpHereHtml(said, refused)")})
    assert out["unknown"]["settings"] == ""
    head = ("Sautium can start, stop and restart HQPlayer here, and change HQPlayer's own settings — its start "
            "settings among them — once it knows how HQPlayer runs. Run this once on this computer, as the user "
            "Sautium runs as: ")
    known = " ".join(out["known"]["here"].split())
    assert (head + "<code>cd /home/u/sautium &amp;&amp; ./sautium hqplayer</code> "
            '<button data-copy-text="cd /home/u/sautium &amp;&amp; ./sautium hqplayer">Copy</button></p>') in known
    unknown = " ".join(out["unknown"]["here"].split())
    assert (head + "<code>./sautium hqplayer</code> in the folder Sautium was installed in "
            '<button data-copy-text="./sautium hqplayer">Copy</button></p>') in unknown
    assert "HQPlayer on this machine" in out["known"]["link"] and "data-go-here" in out["known"]["link"]
    assert out["none"] == {"here": "", "settings": "", "link": ""}


HERE_ROWS_DRIVER = r"""
'use strict';
const escapeHtml = (s) => String(s);
const copyButtonHtml = (attr, label) => `<button ${attr}>${label}</button>`;
const hqpHereWaits = () => false;
const hqpHereFailure = () => '';
const hqpHereState = () => %(state)s;
const noticeState = () => '';
const HQP_HERE_ACTS = [];
const HQP_HERE_WORDS = { running: 'Running', stopped: 'Stopped' }, HQP_CHEVRON = '>';
%(switch)s
%(link)s
%(here)s
const rows = %(rows)s;
const settings = { 'auto-family': 'grayed', 'dac-bits': '20', 'dsd-48k': 'on', log: 'off', 'dsd-6db': 'off',
                   network: 'on', 'short-buffer': 'grayed', blocks: null, 'buffer-time': '10' };
process.stdout.write(JSON.stringify(hqpHereHtml({ agent: true, here: true, controllable: true, rows,
  host: { settings, cards: [] }, requests: {}, dac: {} }, {})));
"""


def test_the_settings_block_draws_the_nodes_one_list():
    """HQP-HERE-2 item 3: the block's rows are host_channel.HQP_ROWS — a
    switch for on/off, a picker with HQPlayer's values in their words —
    each only where HQPlayer's files say it; Control from network only to
    be turned on. They are the settings block's alone (HQP-ORDER-1: it has
    its own place on the screen)."""
    html = _here_rows("'running'")
    here = _here_rows("'running'", part="here")
    assert "HQPlayer's own settings" in html and "data-here-act" not in html
    # the acts are This machine › HQPlayer on this machine's (the owner's word, 2026-12-08)
    assert 'data-here-act="restart"' in here and "data-here-set" not in here and "data-here-start" not in here
    assert "Running" in _here_rows("'running'", part="link")
    assert 'data-here-set="auto-family">Default or lower</button>' in html
    assert 'data-here-set="dac-bits">20</button>' in html
    assert 'data-here-set="buffer-time">10 ms</button>' in html
    assert 'data-here-set="dsd-48k" aria-pressed="true"' in html
    assert 'data-here-set="log" aria-pressed="false"' in html
    assert 'data-here-set="network"' not in html and 'data-here-set="blocks"' not in html
    # a level the row changes says its cost where it is changed (the manual: "may cause overloads")
    assert ('data-here-set="dsd-6db" aria-pressed="false"><span class="knob"></span></button></div>'
            '<p class="hqp-row-hint is-left">Plays DSD files 6 dB louder') in html
    # the author's three FIFO lengths, in the words a listener chooses by (grayed = half: HQPlayer 6's tooltip)
    assert ('data-here-set="short-buffer">Half</button></div>'
            '<p class="hqp-row-hint is-left">Half makes volume changes respond sooner; Minimal is for video or live '
            'sound. A shorter buffer can cause dropouts — Off is best for music.</p>') in html


def test_the_start_settings_are_offered_while_hqplayer_runs():
    """B-305 item 1: what it plays with is read off HQPlayer, so the action
    is there only while it runs, and says when HQPlayer starts with them."""
    html = _here_rows("'running'")
    assert '<button type="button" class="hqp-chip-btn" data-here-start><span>Use what it plays with now</span>' in html
    assert "HQPlayer starts with these after a restart or a reboot of this computer." in html
    assert "data-here-start" not in _here_rows("'stopped'")


def _here_rows(state: str, part: str = "settings") -> str:
    import host_channel
    rows = json.dumps([{**r, "values": [list(v) for v in r["values"]]} for r in host_channel.HQP_ROWS])
    return " ".join(_run(HERE_ROWS_DRIVER % {"state": state, "switch": _const("hqpHereSwitch"),
                                             "link": _function("hqpHereLinkRow(said)"),
                                             "here": _function("hqpHereHtml(said, refused)"),
                                             "rows": rows})[part].split())


def _renderer_part(head: str, end: str) -> str:
    start = SOURCE.index(head) + 1
    return SOURCE[start:SOURCE.index(end, start) + len(end)]


def test_the_settings_follow_filter_and_hqplayer_on_this_computer_is_a_row_under_connection():
    """HQP-ORDER-1, the owner's word of 2026-12-08: "HQPlayer's own settings"
    right after the Filter section. "HQPlayer on this computer" left the
    screen for This machine (his word of the same day, MORE-BUILD-1 Q6): the
    screen keeps a row to it inside Connection. Both holders take the same
    taps."""
    body = _renderer_part("\n      hereShown = hqpHereHtml(here, hereRefused);\n      body.innerHTML = `",
                          "\n      `;\n")
    at = [body.index(mark) for mark in (
        '<div class="profile-group-label">Connection</div>',
        '<div class="stack-holder" data-hqp-here-link>${hereShown.link}</div>',
        '<div class="profile-group-label">Output</div>',
        '<div class="profile-group-label">Filter</div>',
        '<div class="stack-holder" data-hqp-here-settings>${hereShown.settings}</div>',
        '<div class="profile-group-label">Matrix profile</div>',
        "${hqpBenchmarkBlock(",
        "${hqpDiagnosticsBlock(",
        "${libraryBlock}")]
    assert at == sorted(at)
    # the row is inside Connection's card: nothing closes between its label and the row
    assert "</section>" not in body[at[0]:at[1]]
    filter_to_settings = body[at[3]:at[4]]
    # from its label the Filter group holds its card alone, and closes (the card, then the group) before the
    # settings' holder: nothing else opens between them
    assert filter_to_settings.count("</section>") == 2 and filter_to_settings.count("<section") == 1
    assert "data-hqp-here>" not in body and "data-here-act" not in SOURCE[SOURCE.index("async function renderHqplayerSettings"):]
    after = SOURCE.index('<div class="stack-holder" data-hqp-here-settings>${hereShown.settings}</div>')
    listen = SOURCE[after:SOURCE.index("onHereClick));\n", after)]
    assert "body.querySelectorAll('[data-hqp-here-link], [data-hqp-here-settings]')" in listen
    # the row leads to the page; the page takes the acts
    assert "if (e.target.closest('[data-go-here]')) { navigate('more/machine-hqplayer'); return; }" in SOURCE
    page = SOURCE[SOURCE.index("  async function renderMachineHqplayer(root) {"):]
    page = page[:page.index("\n  }\n")]
    assert "sectionFrame(root, 'HQPlayer on this machine', { back: 'more/machine' })" in page
    # nothing drawn until the host's first word (review round 1, L2), then its `here` part
    drawn = page[page.index("const html = hqpHereHtml(here, hereRefused);"):]
    assert drawn.index("if (html.waits) return;") < drawn.index("const drawn = html.here ||")
    assert "hereAct(act.dataset.hereAct)" in page
    # an empty holder is a bare block: no rule gives it a margin or a padding
    css = (REPO_ROOT / "backend" / "static" / "style.css").read_text(encoding="utf-8")
    assert "[data-hqp-here" not in css


HERE_PAINT_DRIVER = r"""
'use strict';
const escapeHtml = (s) => String(s);
const copyButtonHtml = (attr, label) => `<button ${attr}>${label}</button>`;
const hqpHereWaits = () => false;
const hqpHereFailure = () => '';
const noticeState = () => '';
const HQP_HERE_ACTS = [];
const HQP_HERE_WORDS = { running: 'Running', stopped: 'Stopped' }, HQP_CHEVRON = '>';
%(switch)s
%(state)s
%(link)s
%(here)s
// The screen as renderBody leaves it: the two holders, each counting its writes
const holder = () => {
  const h = { writes: 0, html: '' };
  Object.defineProperty(h, 'innerHTML', { get: () => h.html, set: (v) => { h.writes += 1; h.html = v; } });
  return h;
};
const holders = { link: holder(), settings: holder() };
const screen = { querySelector: (sel) => ({ '[data-hqp-here-link]': holders.link,
                                            '[data-hqp-here-settings]': holders.settings })[sel] || null };
const document = { contains: () => true };
const views = [];
const hqpHere = { watch(fn) { views.push(fn); return { abort() {} }; } };
let loads = 0;
const load = () => { loads += 1; };
const detachDiag = () => {};
let here = null;
const hereRefused = { act: '', set: '' };
let hereShown = hqpHereHtml(here, hereRefused);
%(paint)s
%(watch)s
const rows = [{ key: 'log', label: 'Log', values: [['on', 'On'], ['off', 'Off']] }];
const said = (present, settings, answer = 'running') => ({ agent: true, here: true, controllable: true, answer, rows,
  host: settings ? { settings, cards: [] } : {}, requests: {}, dac: { card: 'DAC', heard: true, present } });
const look = () => ({
  link: [holders.link.writes, holders.link.html.includes('on this machine'), holders.link.html.includes('Stopped')],
  settings: [holders.settings.writes, holders.settings.html.includes('own settings'),
             holders.settings.html.includes('aria-pressed="true"')],
});
const out = { watchers: views.length };
const tell = (s) => views.forEach((fn) => fn(s));
tell(said(true, { log: 'off' })); out.first = look();
tell(said(true, { log: 'off' })); out.same = look();
tell(said(true, { log: 'on' })); out.settings_only = look();
tell(said(false, { log: 'on' })); out.here_only = look();
tell(said(false, null)); out.no_settings = look();
out.loads = loads;
tell(said(false, null, 'stopped')); out.stopped = look();
out.stoppedLoads = loads;
process.stdout.write(JSON.stringify(out));
"""


def test_one_watch_event_paints_both_holders_each_only_where_it_changed():
    """HQP-ORDER-1: the row to HQPlayer on this computer (inside Connection)
    and its own settings sit apart, yet one `hqpHere.watch` and one
    paintHere draw both, each compared with its own last HTML — a part that
    did not change keeps its elements (a pressed button stays the same
    element); a node whose host has not read HQPlayer's files leaves the
    settings holder empty. The DAC's state is the page's, not the row's."""
    out = _run(HERE_PAINT_DRIVER % {
        "switch": _const("hqpHereSwitch"),
        "state": _function("hqpHereState(said)"), "link": _function("hqpHereLinkRow(said)"),
        "here": _function("hqpHereHtml(said, refused)"),
        "paint": _renderer_part("\n    function paintHere() {\n", "\n    }\n"),
        "watch": _renderer_part("\n    const hereView = hqpHere.watch(", "\n    });\n")})
    assert out["watchers"] == 1
    assert out["first"] == {"link": [1, True, False], "settings": [1, True, False]}
    assert out["same"] == out["first"]                                       # nothing redrawn
    assert out["settings_only"] == {"link": [1, True, False], "settings": [2, True, True]}
    assert out["here_only"] == {"link": [1, True, False], "settings": [2, True, True]}    # the DAC: not here
    assert out["no_settings"] == {"link": [1, True, False], "settings": [3, False, False]}
    assert out["loads"] == 0                                                 # it ran throughout
    assert out["stopped"] == {"link": [2, True, True], "settings": [3, False, False]}
    assert out["stoppedLoads"] == 1                                          # it stopped: the screen reads again


BENCH_DRIVER = r"""
'use strict';
const window = {};
const escapeHtml = s => String(s).replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
const fmtAbout = s => `about ${Math.round(s / 60)} min`;
const hqpBenchProgress = () => '', hqpLeftLine = () => '', noticeState = () => '';
const HQP_CUDA = {}, HQP_BENCH_OUTCOME = {};
%(block)s
const text = html => html.replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim();
const at = (b) => text(hqpBenchmarkBlock({ connected: true, benchmark: b }));
process.stdout.write(JSON.stringify({
  ready: at({ job: {}, last_run: null, estimate: { points: 40, seconds: 600, mode: 'PCM' } }),
  running: at({ job: { running: true }, last_run: null, estimate: null }),
  none: at({ job: {}, last_run: null, estimate: null, no_estimate: 'state' }),
}));
"""


def test_the_benchmark_block_says_how_a_48k_track_is_judged_and_that_a_run_resumes():
    """AB-4 item 6 (the owner, 2026-12-09: "extend the benchmark if it is the
    problem; it may be stopped and resumed"; the design session: the grid
    stands): the block says what a run plays, that a 48 kHz track is judged
    from the 44.1 kHz results at the same multiple, and — where a run can
    start or runs — that a cancelled run is not lost."""
    start = SOURCE.index("\n  const HQP_BENCH_NO_ESTIMATE = ") + 1
    end = SOURCE.index("\n  }\n", SOURCE.index("\n  function hqpBenchmarkBlock(", start)) + len("\n  }")
    out = _run(BENCH_DRIVER % {"block": SOURCE[start:end]})
    twins = ("Each filter is measured from a 44.1 kHz test signal (in PCM, a 96 kHz one too), and your own "
             "setting from 48 kHz. For a track at 48 kHz, Compare by ear starts from the 44.1 kHz results at "
             "the same multiple (768 kHz from 705.6 kHz) and, where it can, measures each filter before it "
             "plays it.")
    resume = "You can cancel a run at any time: the next run goes on from where it stopped."
    assert twins in out["ready"] and resume in out["ready"]
    assert twins in out["running"] and resume in out["running"]
    assert twins in out["none"] and resume not in out["none"]


BENCH_ASK_DRIVER = r"""
'use strict';
const asked = [];
const window = { confirmDestructive: async (d) => { asked.push(d.message); return false; } };
const escapeHtml = s => String(s), escapeProfileHtml = escapeHtml, fmtAbout = escapeHtml, fmtRateLabel = escapeHtml;
%(block)s
const s = (across) => ({ label: 'HQPlayer', benchmark: { volume_control: true, cuda: true, estimate: {
  points: 4, seconds: 60, mode: 'PCM', across: { auto: across, points: 2, conversions: [{ source: 48000, rate: 705600 }] } } } });
(async () => {
  await runHqpBenchmark(s(true), null);
  await runHqpBenchmark(s(true), 'sdm');
  await runHqpBenchmark(s(true), null, { name: 'xtr-mp' });
  await runHqpBenchmarkAcross(s(true));
  await runHqpBenchmarkAcross(s(false));
  process.stdout.write(JSON.stringify(asked));
})();
"""


def test_every_question_before_a_benchmark_says_a_playlist_made_in_hqplayer_goes():
    """The queue comes back after a run; what the person put together in
    HQPlayer's own window does not, and was cleared unsaid (B-605)."""
    start = SOURCE.index("\n  const HQP_OWN_LIST_GOES = ") + 1
    end = SOURCE.index("\n  }\n", SOURCE.index("\n  async function runHqpBenchmark(", start)) + len("\n  }")
    asked = _run(BENCH_ASK_DRIVER % {"block": SOURCE[start:end]})
    assert len(asked) == 5
    for question in asked:
        assert ("Your queue comes back when it is done. "
                "A playlist made in HQPlayer itself is cleared: save it there first.") in question


RATE_DRIVER = r"""
'use strict';
%(escape)s
%(fmt)s
%(range)s
%(mark)s
%(row)s
%(paint)s
// The Rate row's three places, as the screen draws them; `writes` counts what
// each paint changed
const writes = { beside: 0, readout: 0, mark: 0 };
const place = (key, prop) => {
  const box = { dataset: {} };
  let value = '';
  Object.defineProperty(box, prop, { get: () => value, set: (v) => { value = v; writes[key]++; } });
  return box;
};
const beside = place('beside', 'textContent'), readout = place('readout', 'textContent');
const mark = place('mark', 'innerHTML');
const picker = { querySelector: (sel) => ({ '[data-hqp-rate-now]': beside, '[data-hqp-rate-mark]': mark })[sel] || null };
const reading = { querySelector: (sel) => ({ '[data-hqp-rate-readout]': readout, '[data-hqp-rate-mark]': mark })[sel] || null };
const rates = (...hz) => [0, ...hz].map((rate, index) => ({ index, rate }));
const headroom = { rates: { 705600: { class: 'tight', speed: 1.28, n: 1, settled: true },
                            768000: { class: 'no', speed: 0.91, n: 1, settled: true } } };
const pcm = { state: { rate: 0 }, rates: rates(44100, 88200, 705600, 768000), headroom };
const sdm = { state: { rate: 0 }, rates: rates(2822400, 5644800, 11289600) };
const explicit = { ...pcm, state: { rate: 3 } };
const plays = (hz, src) => ({ state: 'playing', active_rate: hz, src_rate: src, output: { type: 'hqplayer' } });
const row = (s, st) => { const r = hqpRateRow(s, st); return { beside: r.beside, readout: r.readout, hz: r.hz, mark: r.mark }; };
const out = {
  pcm: row(pcm, plays(705600, 44100)),
  sdm: row(sdm, plays(11289600, 2822400)),
  sdm48: row(sdm, plays(12288000, 48000)),
  paused: row(pcm, { ...plays(705600, 44100), state: 'paused' }),
  explicit: row(explicit, plays(705600, 44100)),
  adaptive: row(explicit, plays(352800, 44100)),
  external: row(pcm, { state: 'stopped', hqplayer_plays: true, active_rate: 705600, source: 'external',
                       output: { type: 'hqplayer' } }),
  stopped: row(pcm, { state: 'stopped', output: { type: 'hqplayer' } }),
  stoppedSaying: row(pcm, { state: 'stopped', active_rate: 705600 }),
  elsewhere: row(pcm, { state: 'playing', src_rate: 44100, output: { type: 'dlna' } }),
  down: row(pcm, { state: 'disconnected' }),
  before: row(pcm, undefined),
  listless: row({ state: { rate: 0 }, rates: null }, plays(705600, 44100)),
};
// Live: the screen drawn stopped, then each status painted in place
const drawn = hqpRateRow(pcm, { state: 'stopped' });
beside.textContent = drawn.beside; mark.dataset.hqpRateMark = String(drawn.hz); mark.innerHTML = drawn.mark;
writes.beside = writes.mark = 0;
const look = () => ({ beside: beside.textContent, hz: mark.dataset.hqpRateMark, mark: mark.innerHTML,
                      writes: { ...writes } });
out.live = [];
for (const st of [plays(705600, 44100), plays(705600, 44100), plays(768000, 48000), { state: 'stopped' }]) {
  paintHqpRateRow(picker, hqpRateRow(pcm, st), true);
  out.live.push(look());
}
// A status that makes the screen read HQPlayer again: the text at once, the
// mark left to the redraw
paintHqpRateRow(picker, hqpRateRow(pcm, plays(768000, 48000)), false);
out.reading = look();
// Where HQPlayer lists no rates to pick: the row's value is the rate
const alone = { state: { rate: 0 }, rates: rates() };
out.readout = [];
for (const st of [plays(705600, 44100), { state: 'stopped' }]) {
  paintHqpRateRow(reading, hqpRateRow(alone, st), true);
  out.readout.push(readout.textContent);
}
process.stdout.write(JSON.stringify(out));
"""


def test_the_rate_row_names_the_rate_hqplayer_plays_at_beside_auto_and_follows_each_status():
    """B-522, the owner's words and place (2026-12-20): while the Rate
    picker's auto entry is the one set and a track plays (or is paused), the
    rate HQPlayer's output runs at — the player status's `active_rate` — is
    plain text before the control, named by fmtRateLabel: "705.6 kHz" in
    PCM, "DSD256" in SDM — and while another app's track plays under the
    node's stopped spot (`hqplayer_plays`). Nothing beside an explicit rate,
    while stopped (whatever a stopped Status says), while another output
    plays, or before the first status. Each status paints it in place, only
    where it changed; the row's headroom mark is read at the rate that plays,
    else the rate set (the server's setting), and waits for the redraw where
    the status makes the screen read HQPlayer again; where HQPlayer lists no
    rates to pick the row's value is that rate."""
    out = _run(RATE_DRIVER % {"escape": _function("escapeHtml(s)"), "fmt": _function("fmtRateLabel(hz)"),
                              "range": _function("hqpSpeedRange(lo, hi)"),
                              "mark": _function("hqpHeadroomMark(entry, { onlyShort = false } = {})"),
                              "row": _function("hqpRateRow(s, status)"),
                              "paint": _function("paintHqpRateRow(root, row, withMark)")})
    assert out["pcm"]["beside"] == "705.6 kHz" and out["pcm"]["hz"] == 705600
    assert out["pcm"]["mark"].endswith("1.3×</span>")               # the mark at the rate that plays
    assert out["sdm"]["beside"] == "DSD256" and out["sdm48"]["beside"] == "DSD256 (48k)"
    assert out["paused"]["beside"] == "705.6 kHz"
    assert out["explicit"]["beside"] == "" and out["explicit"]["hz"] == 705600
    assert out["explicit"]["mark"] == out["pcm"]["mark"]
    # under HQPlayer's adaptive output rate a track plays under the rate set: the mark is the rate that plays
    assert (out["adaptive"]["beside"], out["adaptive"]["hz"], out["adaptive"]["readout"]) == ("", 352800, "352.8 kHz")
    assert out["external"]["beside"] == "705.6 kHz" and out["external"]["hz"] == 705600
    for nothing in ("stopped", "stoppedSaying", "elsewhere", "down", "before"):
        assert out[nothing] == {"beside": "", "readout": "—", "hz": 0, "mark": ""}, nothing
    assert out["listless"]["beside"] == ""                         # no list: Auto is not known to be set
    assert [(s["beside"], s["hz"]) for s in out["live"]] == [
        ("705.6 kHz", "705600"), ("705.6 kHz", "705600"), ("768 kHz", "768000"), ("", "0")]
    assert out["live"][2]["mark"].endswith("0.9×</span>") and out["live"][3]["mark"] == ""
    # the same status twice writes nothing
    assert out["live"][0]["writes"] == out["live"][1]["writes"] == {"beside": 1, "readout": 0, "mark": 1}
    assert out["live"][3]["writes"] == {"beside": 3, "readout": 0, "mark": 3}
    assert (out["reading"]["beside"], out["reading"]["hz"], out["reading"]["mark"]) == ("768 kHz", "0", "")
    assert out["readout"] == ["705.6 kHz", "—"]


def test_the_rate_text_stands_before_the_control_which_keeps_saying_auto():
    """B-522: the control is unchanged — its trigger and its Auto option say
    "Auto" — and the text sits in the room between the row's label and the
    control, in a column of its own: the label and the control keep theirs,
    so nothing moves as the text comes and goes. The screen's own status
    listener paints it; no read, no redraw."""
    body = _renderer_part("\n      hereShown = hqpHereHtml(here, hereRefused);\n      body.innerHTML = `",
                          "\n      `;\n")
    rate = body[body.index('<span class="hqp-row-label">Rate '):]
    rate = rate[:rate.index("</div>")]
    assert ('? `<span class="hqp-rate-now" data-hqp-rate-now>${escapeHtml(rateRow.beside)}</span>'
            "${knobTrigger('rate', 'hqpRate')}`") in rate
    assert "options: (s.rates || []).map(r => ({ id: r.index, label: r.rate ? fmtRateLabel(r.rate) : 'Auto'," in SOURCE
    listener = _renderer_part("\n    const onDiagnosis = (e) => {\n", "\n    };\n")
    assert "if (lastState) paintHqpRateRow(screen, hqpRateRow(lastState, statusMet), !reload);" in listener
    assert listener.index("paintHqpRateRow(") < listener.index("if (reload) load();")
    # a redraw names the rate by the last status the screen met, never a status the page no longer holds
    assert "const rateRow = hqpRateRow(s, statusMet);" in SOURCE
    css = (REPO_ROOT / "backend" / "static" / "style.css").read_text(encoding="utf-8")
    assert ".hqp-row.hqp-rate-row { grid-template-columns: auto minmax(0, 1fr) auto; }" in css
