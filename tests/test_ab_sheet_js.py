"""Compare by ear's lines under a step (AB-2): their own filter's slow start
said (B-131, C3), and the long-pause warning (W20) read off the step's own
silence. backend/static/app-shell.js's `abNum` and its block from `abOwnSlow`
to `abAnswers` are cut from the file and run under Node. Skipped where Node
is not."""

import json
import re
import shutil
import subprocess

import pytest

from tests.conftest import REPO_ROOT

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")

_RUN = r"""
const fs = require('node:fs');
const shell = fs.readFileSync(process.argv[process.argv.length - 2], 'utf8');
const cut = (from, to) => {
  const a = shell.indexOf(from), b = shell.indexOf(to, a);
  if (a < 0 || b < 0) throw new Error('marker not found: ' + (a < 0 ? from : to));
  return shell.slice(a, b);
};
const escapeHtml = s => String(s).replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
const line = shell.split('\n').find(l => l.includes('const abNum = '));
eval(line + cut('function abOwnSlow', 'function abAnswers'));
const views = JSON.parse(process.argv[process.argv.length - 1]);
console.log(JSON.stringify(views.map(v => abWarnings(v, v.own))));
"""


def _warnings(*views):
    out = subprocess.run([NODE, "-e", _RUN, str(REPO_ROOT / "backend" / "static" / "app-shell.js"),
                          json.dumps(views)], capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def test_their_slow_filter_and_a_steps_long_silence_are_said_on_their_own():
    plain, slow, long_step, both, not_theirs = _warnings(
        {"own_slow": None, "long_silence": False, "sdm": False, "own": True},
        {"own_slow": 12.3, "long_silence": False, "sdm": False, "own": True},
        {"own_slow": None, "long_silence": True, "sdm": False, "own": True},
        {"own_slow": 12.3, "long_silence": True, "sdm": True, "own": True},
        {"own_slow": 12.3, "long_silence": False, "sdm": False, "own": False})
    assert plain == ""
    assert slow == ('<p class="ab-warn">Your filter takes <span class="ab-num">12.3 s</span> to start here, '
                    'so the pause before it is long.</p>')
    assert long_step == '<p class="ab-warn">Long pauses make small differences harder to hear.</p>'
    assert both.startswith(slow) and "Long pauses" in both and "click between fragments" in both
    # a step that plays another's filter (the chain's next one) says nothing of theirs
    assert not_theirs == ""


_RUN_AB3 = r"""
const fs = require('node:fs');
const shell = fs.readFileSync(process.argv[process.argv.length - 2], 'utf8');
const cut = (from, to) => {
  const a = shell.indexOf(from), b = shell.indexOf(to, a);
  if (a < 0 || b < 0) throw new Error('marker not found: ' + (a < 0 ? from : to));
  return shell.slice(a, b);
};
const escapeHtml = s => String(s).replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
const line = shell.split('\n').find(l => l.includes('const abNum = '));
eval(line + cut('function fmtAbout', '// The run') + cut('function abReadying', 'function abLoop')
     + cut('// The silence before the step', 'function abAnswers'));
const cases = JSON.parse(process.argv[process.argv.length - 1]);
console.log(JSON.stringify(cases.map(c => ({
  replays: abReplays({ view: c.view, local: c.local || {} }),
  state: abStateLine({ view: c.view, local: c.local || {}, sound: c.sound || null }, !!c.sound),
  gaps: abGaps(c.view),
}))));
"""


def _ab3(*cases):
    out = subprocess.run([NODE, "-e", _RUN_AB3, str(REPO_ROOT / "backend" / "static" / "app-shell.js"),
                          json.dumps(cases)], capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def _step(kind, labels, **kw):
    return {"phase": "testing", "form": "chain", "silence_s": None, "gaps": [], "passage": {"length_s": 8},
            "step": {"kind": kind, "labels": labels, "answerable": True, "replay": True, **kw}}


def test_each_side_or_both_is_played_again_by_its_name_and_a_replay_shows_as_it_plays():
    """AB-3 A3-1/2/3/5/6: the replay buttons name the step's fragments; they
    wait while a replay plays (the answer stays open); between steps the
    progress line says what is made ready, the speed play's first (A3-10)."""
    first, later, check, pair, during, tapped, ahead, measuring = _ab3(
        {"view": _step("first", ["yours", "next"])},
        {"view": _step("step", ["before", "next"])},
        {"view": _step("check", ["before", "yours"])},
        {"view": {**_step("round", ["1", "2"]), "form": "pair"}},
        {"view": _step("step", ["before", "next"], replay=False),
         "sound": {"which": "before", "start": 0, "end": 1e12}},
        {"view": _step("step", ["before", "next"]), "local": {"replay": 3}},
        {"view": {**_step("step", ["before", "next"], answerable=False, replay=False), "ahead": True,
                  "warm": {"done": 1, "of": 3}, "measuring": None}},
        {"view": {**_step("step", ["before", "next"], answerable=False, replay=False), "ahead": True,
                  "warm": {"done": 0, "of": 3}, "measuring": {"done": 1, "of": 2, "each_s": 40}}})
    def words(html):
        return re.findall(r">([^<>]+)</button>", html)
    assert words(first["replays"]) == ["▶ Yours", "▶ The next one", "▶ Both again"]
    assert words(later["replays"]) == ["▶ The one before", "▶ The next one", "▶ Both again"]
    assert words(check["replays"]) == ["▶ The one before", "▶ Yours", "▶ Both again"]
    assert words(pair["replays"]) == ["▶ 1", "▶ 2", "▶ Both again"]
    assert " disabled" not in first["replays"] and first["state"] == "<strong>Your answer</strong>"
    assert during["replays"].count(" disabled") == 3 and during["state"] == "<strong>The one before</strong>"
    assert tapped["replays"].count(" disabled") == 3
    assert ahead["state"] == ('Getting <span class="ab-num">3</span> filters ready · '
                              '<span class="ab-num">1</span> of <span class="ab-num">3</span>')
    assert measuring["state"] == ('Measuring how fast each runs here · <span class="ab-num">2</span> of '
                                  '<span class="ab-num">2</span> — about 1 min')


def test_the_chains_silences_are_said_as_each_was_heard():
    """The owner, 2026-12-08: the chain plays unaligned — the silence before
    each fragment is said as it was heard, none before the first is over,
    and the silence under way names no length."""
    none, heard, silent = _ab3(
        {"view": _step("step", ["before", "next"], answerable=False, replay=False)},
        {"view": {**_step("step", ["before", "next"]), "gaps": [2.1, 3.4]}},
        {"view": {**_step("step", ["before", "next"], answerable=False, replay=False), "gaps": [2.1]}})
    assert none["gaps"] == ""
    assert heard["gaps"] == ('<p class="ab-warn">Silence before each: <span class="ab-num">2.1 s</span> and '
                             '<span class="ab-num">3.4 s</span> · fragment <span class="ab-num">8 s</span></p>')
    assert silent["state"] == "Silence"


# -- AB-4: the screens' new lines, drawn whole -----------------------------------------------

_RUN_AB4 = r"""
const fs = require('node:fs');
const shell = fs.readFileSync(process.argv[process.argv.length - 2], 'utf8');
const cut = (from, to) => {
  const a = shell.indexOf(from), b = shell.indexOf(to, a);
  if (a < 0 || b < 0) throw new Error('marker not found: ' + (a < 0 ? from : to));
  return shell.slice(a, b);
};
const escapeHtml = s => String(s).replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
eval(cut('  function fmtDuration(', '  function fmtDurationLong') + cut('  function fmtRateLabel(', '\n  }\n') + '\n  }\n'
     + cut('  function hqpHeadroomMark', '  // A swing') + cut('  function hqpSpeedRange', '\n  }\n') + '\n  }\n'
     + cut('  const AB_X = ', '  // A tap on the sheet') + ';globalThis.AB_SCREENS = AB_SCREENS;');
const cases = JSON.parse(process.argv[process.argv.length - 1]);
console.log(JSON.stringify(cases.map(c => c.mark ? hqpHeadroomMark(c.mark)
  : c.overlay ? abOverlay({ view: c.view, local: {}, overlay: c.overlay, screen: 'open' })
  : AB_SCREENS[c.screen]({ view: c.view || null, refusal: c.refusal || null, local: c.local || {},
                           line: '', waitPlay: !!c.waitPlay }))));
"""


def _ab4(*cases):
    out = subprocess.run([NODE, "-e", _RUN_AB4, str(REPO_ROOT / "backend" / "static" / "app-shell.js"),
                          json.dumps(cases)], capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def _ready(**kw):
    v = {"phase": "ready", "seq": 3, "form": "pair", "second": None, "learned": 0,
         "passage": {"from_s": 30, "length_s": 10, "was_s": 30}, "track": {"title": "T", "artist": "A", "length": 200},
         "yours": {"name": "sinc-MG"}, "chain": {"to_hear": 6, "left_out": [], "history": [], "refused": None},
         "seconds": {"list": [{"name": "xtr-mp"}], "left_out": [], "empty": None},
         "context": {"words": "PCM 1x · 44.1 kHz → 705.6 kHz"}, "say": None, "sdm": False}
    v.update(kw)
    return v


def _text(html):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html)).replace(" .", ".").replace(" ,", ",").strip()


def test_find_my_filter_refused_says_why_from_the_view_and_opens_once_a_try_takes_one_in():
    """Review round 3: the chain refused at the open stayed off for the
    whole sitting — the client's copy of the refusal — though "Try it" on
    a filter left out could give it a candidate, and its left-out list was
    not reachable. The view says the refusal while there is one, with the
    list and its "Try it"."""
    left = [{"name": "sinc-MG", "why": "Took too much to build at 44.1 kHz → 705.6 kHz on 6.3.2", "try": True}]
    refused, opened, listed = _ab4(
        {"screen": "open", "view": _ready(chain={"to_hear": 0, "left_out": left, "history": [], "refused": {
            "message": "Every other filter took too much to build before on this computer: Try it on one "
                       "measures it now.", "way": None}})},
        {"screen": "open", "view": _ready(chain={"to_hear": 1, "left_out": [], "history": [], "refused": None})},
        {"overlay": "reasons", "view": _ready(chain={"to_hear": 0, "left_out": left, "history": [],
                                                    "refused": None})})
    opt = re.search(r'<div class="ab-opt[^"]*"[^>]*data-form="chain"[^>]*>', refused).group(0)
    assert 'aria-disabled="true"' in opt
    assert ("Every other filter took too much to build before on this computer: Try it on one measures it now. "
            "1 left out ›") in _text(refused)
    assert 'aria-disabled' not in re.search(r'<div class="ab-opt[^"]*"[^>]*data-form="chain"[^>]*>', opened).group(0)
    assert "Yours against one other at a time · 1 to hear" in _text(opened)
    assert 'data-ab="try" data-name="sinc-MG"' in listed


def test_play_on_the_first_screen_plays_his_filter_in_either_form_and_start_waits_for_a_second():
    """AB-4 items 7 and 8 (the owner's screen and word, 12-09): with Find my
    filter refused the page sat on "Two filters, blind" with no second, Play
    and Start off and nothing said; and Play played the pair's 1 and 2. Now
    Play is never off for want of a second — one bar, "Plays it with your
    filter" in either form — the pair's option says to choose the second
    first, and Start says why it waits."""
    alone, played, chosen, chain = _ab4({"screen": "open", "view": _ready()},
                                        {"screen": "open", "view": _ready(learned=2)},
                                        {"screen": "open", "view": _ready(second="xtr-mp")},
                                        {"screen": "open", "view": _ready(form="chain")})
    for html in (alone, chosen, chain):
        assert "disabled" not in re.search(r'<button[^>]*data-ab="learn"[^>]*>', html).group(0)
        assert html.count('data-ab-frag="') == 1 and 'data-ab-frag=""' in html and "ab-pairbars" not in html
        assert "Plays it with your filter" in html
    assert ('Yours, sinc-MG. <button class="ab-link" type="button" data-ab-ov="pick">'
            'Choose the filter to compare yours with first ›</button>') in alone
    begin = re.search(r'<button[^>]*data-ab="begin"[^>]*>', alone).group(0)
    assert "disabled" in begin and "Start needs a filter to compare yours with." in alone
    assert "Played 2 times" in _text(played)
    assert "Choose the filter" not in chosen and "Start needs" not in chosen
    assert "disabled" not in re.search(r'<button[^>]*data-ab="begin"[^>]*>', chosen).group(0)
    assert "Yours, sinc-MG, against xtr-mp" in _text(chosen)


def test_earlier_answers_show_as_lines_with_start_again():
    v = _ready(form="chain", chain={"to_hear": 6, "left_out": [], "history": [
        "9 Dec: phase — no difference heard; where it cuts — no difference heard"]})
    html, = _ab4({"screen": "open", "view": v})
    assert "9 Dec: phase — no difference heard; where it cuts — no difference heard" in html
    assert ('Earlier answers only set the order here. <button class="ab-link" type="button" data-ab="fresh">'
            'Start again ›</button>') in html
    plain, = _ab4({"screen": "open", "view": _ready(form="chain")})
    assert 'data-ab="fresh"' not in plain


def test_a_filter_left_out_by_its_speed_has_try_it_and_a_refusal_has_none():
    v = _ready(form="chain", chain={"to_hear": 6, "history": [], "left_out": [
        {"name": "sinc-MG", "why": "Too slow here: 0.9×", "try": True},
        {"name": "ringy", "why": "HQPlayer refuses it at this setting", "try": False}]})
    html, = _ab4({"overlay": "reasons", "view": v})
    assert html.count('data-ab="try"') == 1
    assert '<button class="hqp-chip-btn" type="button" data-ab="try" data-name="sinc-MG">Try it</button>' in html


def test_stopped_at_auto_gives_both_ways_on_one_page():
    """AB-4 item 5: one page, two ways in — play the track, or choose a rate
    from HQPlayer's list; nothing else to tap but Cancel."""
    html, waiting = _ab4(
        {"screen": "autoRate", "refusal": {"message": "HQPlayer is stopped and its output rate is Auto.",
                                           "code": "auto_rate",
                                           "rates": [{"index": 3, "rate": 705600, "words": "705.6 kHz"},
                                                     {"index": 4, "rate": 768000, "words": "768 kHz"}]}},
        {"screen": "autoRate", "waitPlay": True,
         "refusal": {"message": "m", "code": "auto_rate", "rates": []}})
    assert _text(html).startswith("Compare by ear HQPlayer is stopped and its output rate is Auto. Either Play the "
                                  "track HQPlayer chooses the rate as it plays, and the comparison starts at it. "
                                  "▶ Play and compare Or Choose an output rate The comparison uses it, and sets "
                                  "Auto back when it ends. 705.6 kHz 768 kHz")
    assert re.findall(r'data-ab="rate" data-index="(\d+)"', html) == ["3", "4"]
    assert 'data-ab="play-first"' in html and "Waiting for HQPlayer" not in html
    assert "Waiting for HQPlayer to play…" in waiting and "HQPlayer lists no rate for this track." in waiting


def test_the_chains_end_asks_keep_yours_by_default_and_offers_to_keep_listening():
    """AB-4 item 4 and the end's words (the design session, 2026-12-09)."""
    view = lambda end: {"phase": "end", "seq": 9, "end": end, "say": None}
    both, lighter, more = _ab4(
        {"screen": "end", "view": view({"more": True, "unheard": 4, "lighter": {
            "name": "xtr-mp", "speed": 9.1, "yours": "sinc-MG", "yours_speed": 5.1}})},
        {"screen": "end", "view": view({"more": False, "unheard": 0, "lighter": {
            "name": "xtr-mp", "speed": 9.1, "yours": "sinc-MG", "yours_speed": 5.1}})},
        {"screen": "end", "view": view({"more": True, "unheard": 1, "lighter": None})})
    assert _text(both) == ("Find my filter Keep yours, or take the lighter one? You heard no difference between "
                           "yours, sinc-MG, and xtr-mp. xtr-mp is lighter here: it runs at 9.1×, yours at 5.1×. "
                           "Each kind of difference was answered in this sitting, and 4 filters are not "
                           "heard yet. Keep listening to hear them. Keep mine: sinc-MG Take xtr-mp Keep listening")
    assert re.search(r'class="btn-primary"[^>]*data-lighter="0"', both)
    assert "Keep listening" not in lighter
    assert _text(more).endswith("1 filter is not heard yet. Keep listening to hear them. Keep listening See the result")
    assert re.search(r'class="btn-primary"[^>]*data-more="1"', more)


def test_a_key_that_dropped_out_is_marked_as_that_in_the_picker():
    """One verdict (Q-V1): before AB-4 a dropout at 1.3× read as a green
    1.3× here and "too slow" in Compare by ear; now both say it drops out."""
    dropped, kept = _ab4({"mark": {"class": "no", "speed": 1.3, "n": 1, "settled": True, "dropout": True}},
                         {"mark": {"class": "ok", "speed": 1.3, "n": 1, "settled": True, "dropout": False}})
    assert dropped == ('<span class="hqp-hr is-no" title="Drops out here: HQPlayer fell behind at 1.30× on this '
                       'HQPlayer"><span class="hqp-hr-dot"></span>drops out</span>')
    assert 'class="hqp-hr is-ok"' in kept and "1.3×" in kept


_LEFT_ON = r"""
'use strict';
const shell = require('fs').readFileSync(process.argv[1], 'utf8');
const a = shell.indexOf("  NOTICE_COPY['hqplayer.ab_left_on'] = ");
const b = shell.indexOf("\n  };\n", a) + 5;
const escapeHtml = s => String(s).replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
const NOTICE_COPY = {}, sent = [], toasts = [];
const notices = { toast: t => toasts.push(t.title) };
const postHqpFilter = async (name, slot) => { sent.push([name, slot]); return { ok: true }; };
eval(shell.slice(a, b));
const c = NOTICE_COPY['hqplayer.ab_left_on']({ data: { left_on: 'poly-sinc-short-mp', yours: 'poly-sinc-gauss-xla',
                                                     slot: '1x', mode: 'pcm', hqplayer: 'fake' } });
c.action.run().then(() => console.log(JSON.stringify({ title: c.title, text: c.text, label: c.action.label,
                                                       sent, toasts })));
"""


def test_another_app_taking_hqplayer_is_said_and_his_filter_goes_back_on_his_tap_alone():
    """AB-4 O6 (the design session, 2026-12-09): a sitting another app took
    HQPlayer from writes nothing to it (AB-1 §2.4) and said nothing; the
    filter it left there in place of his own is said, and "Put mine back"
    sets his own — on the tap, in the sitting's slot."""
    out = json.loads(subprocess.run([NODE, "-e", _LEFT_ON, str(REPO_ROOT / "backend" / "static" / "app-shell.js")],
                                    capture_output=True, text=True, check=True).stdout)
    assert out == {"title": "Compare by ear ended",
                   "text": "Another app took HQPlayer. It may still be playing with poly-sinc-short-mp; yours is "
                           "poly-sinc-gauss-xla.",
                   "label": "Put mine back", "sent": [["poly-sinc-gauss-xla", "1x"]],
                   "toasts": ["Your filter is back"]}
