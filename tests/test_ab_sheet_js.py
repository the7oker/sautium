"""Compare by ear's sheet, its lines and screens drawn under Node — from
AB-2's lines under a step (their own filter's slow start, B-131, C3; the
long-pause warning, W20, read off the step's own silence) to AB-5's blind
steps, warm-up after the choice and end. The sheet's block is cut from
backend/static/app-shell.js and run under Node. Skipped where Node is not."""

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
eval(line + cut('function abBuilding', 'function abLoop')
     + cut('// Either side, or both, played again', 'function abAnswers'));
const cases = JSON.parse(process.argv[process.argv.length - 1]);
console.log(JSON.stringify(cases.map(c => ({
  replays: abReplays({ view: c.view, local: c.local || {} }),
  state: abStateLine({ view: c.view, local: c.local || {}, sound: c.sound || null }, !!c.sound),
}))));
"""


def _ab3(*cases):
    out = subprocess.run([NODE, "-e", _RUN_AB3, str(REPO_ROOT / "backend" / "static" / "app-shell.js"),
                          json.dumps(cases)], capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def _step(labels, **kw):
    return {"phase": "testing", "form": "chain", "silence_s": None, "passage": {"length_s": 8},
            "step": {"labels": labels, "answerable": True, "replay": True, **kw}}


def test_each_side_or_both_is_played_again_by_its_letter_and_a_replay_shows_as_it_plays():
    """AB-3 A3-1/2/3/6, blind since AB-5: the replay buttons say A and B in
    either form — never what a fragment is; they wait while a replay plays
    (the answer stays open); between steps the progress line says what is
    made ready, the speed play's first (A3-10)."""
    chain, check, pair, during, tapped, learning, ahead, measuring, building, own = _ab3(
        {"view": _step(["A", "B"])},
        {"view": _step(["A", "B"])},
        {"view": {**_step(["A", "B"]), "form": "pair"}},
        {"view": _step(["A", "B"], replay=False),
         "sound": {"which": "B", "start": 0, "end": 1e12}},
        {"view": _step(["A", "B"]), "local": {"replay": 3}},
        {"view": {"phase": "learning", "form": "chain", "step": None, "passage": {"length_s": 8}},
         "sound": {"which": "yours", "start": 0, "end": 1e12}},
        {"view": {**_step(["A", "B"], answerable=False, replay=False), "ahead": True,
                  "warm": {"done": 1, "of": 3}, "measuring": None}},
        {"view": {**_step(["A", "B"], answerable=False, replay=False), "ahead": True,
                  "warm": {"done": 0, "of": 3}, "measuring": {"done": 1, "of": 2}}},
        {"view": {**_step(["A", "B"], answerable=False, replay=False), "ahead": True,
                  "warm": {"done": 0, "of": 3}, "measuring": {"done": 1, "of": 2}, "building": "long"}},
        {"view": {"phase": "learning", "form": "chain", "step": None, "passage": {"length_s": 8}, "building": "own"}})
    def words(html):
        return re.findall(r">([^<>]+)</button>", html)
    for case in (chain, check, pair):
        assert words(case["replays"]) == ["▶ A", "▶ B", "▶ Both again"]
        assert " disabled" not in case["replays"] and case["state"] == "your answer"
    assert during["replays"].count(" disabled") == 3 and during["state"] == "<strong>B</strong>"
    assert tapped["replays"].count(" disabled") == 3
    assert learning["state"] == "<strong>Yours</strong>"
    assert ahead["state"] == ('Getting <span class="ab-num">3</span> filters ready · '
                              '<span class="ab-num">1</span> of <span class="ab-num">3</span>')
    # no figure for what is left: the warm-up's screen says it as a range (review round 1)
    assert measuring["state"] == ('Measuring how fast each runs here · <span class="ab-num">2</span> of '
                                  '<span class="ab-num">2</span>')
    # HQPlayer silent in a build (AB-5b): said, and no filter named mid-test
    assert building["state"] == "HQPlayer is still preparing a filter. Some take a minute or more to start."
    # ▶ Play met their own filter's build past the bound: said while HQPlayer's answer is waited for
    assert own["state"] == ("Your filter took over a minute to start at this setting, so nothing can be compared "
                            "with it here. The comparison ends as soon as HQPlayer answers.")


def test_the_silence_under_way_names_no_length():
    silent, = _ab3({"view": _step(["A", "B"], answerable=False, replay=False)})
    assert silent["state"] == "silence"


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
eval(cut('  const HQP_OWN_LIST_GOES = ', '\n') + cut('  function fmtDuration(', '  function fmtDurationLong') + cut('  function fmtRateLabel(', '\n  }\n') + '\n  }\n'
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
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))
    for a, b in ((" .", "."), (" ,", ","), (" :", ":"), ("( ", "("), (" )", ")")):
        text = text.replace(a, b)
    return text.strip()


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
    and Start off and nothing said; and Play played the pair's two. Now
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
    # said before Start: a comparison clears what the person put together in HQPlayer's window
    assert "A playlist made in HQPlayer itself is cleared: save it there first." in _text(chosen)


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


def test_the_chains_end_offers_only_to_keep_listening():
    """AB-4's end words (the design session, 2026-12-09); what he keeps is
    asked at the result since AB-5, never here."""
    view = lambda end: {"phase": "end", "seq": 9, "end": end, "say": None}
    more, one = _ab4({"screen": "end", "view": view({"more": True, "unheard": 4})},
                     {"screen": "end", "view": view({"more": True, "unheard": 1})})
    assert _text(more) == ("Find my filter Every kind of difference has had its answer. Each kind of difference "
                           "was answered in this sitting, and 4 filters are not heard yet. Keep listening to hear "
                           "them. Keep listening See the result")
    assert _text(one).endswith("1 filter is not heard yet. Keep listening to hear them. Keep listening See the result")
    assert re.search(r'class="btn-primary"[^>]*data-more="1"', more) and "data-lighter" not in more


# -- AB-5: blind steps, the warm-up after the choice, the end's choice ---------------------------

def _testing(form, **kw):
    v = {"phase": "testing", "seq": 12, "form": form, "silence_s": None, "long_silence": False,
         "passage": {"length_s": 10}, "own_slow": 12.3, "own_long": None, "sdm": False, "ahead": False, "say": None,
         "yours": {"name": "sinc-MG", "speed": 5.1}, "second": "xtr-mp",
         "step": {"n": 2, "answerable": True, "replay": True, "labels": ["A", "B"]}}
    v.update(kw)
    return v


def test_a_step_of_find_my_filter_is_a_and_b_and_says_nothing_of_which_is_his():
    """The owner, 2026-12-10: "the chain is not blind". A step shows A and
    B, asks which he preferred, and answers A / No difference / B — no
    filter's name, no "yours", "the next one" or "the one before", and not
    his own filter's slow start, which would say which side it is. Review
    round 1: nor each side's own silence (his filter's recurs from step to
    step), and the dots count every step played — the focus check, the
    step after it, is drawn as any step, with no total beside it."""
    chain, check, pair = _ab4({"screen": "chain", "view": _testing("chain")},
                              # as the sitting sends it: the step after, whatever it is
                              {"screen": "chain", "view": _testing("chain", step={
                                  "n": 3, "answerable": True, "replay": True, "labels": ["A", "B"]})},
                              {"screen": "pair", "view": _testing("pair", step={
                                  "kind": "round", "n": 3, "of": 10, "answerable": True, "replay": True,
                                  "labels": ["A", "B"]})})
    for html in (chain, check):
        assert re.findall(r'data-ab="answer"\s+data-answer="(\w+)">([^<]+)<', html) == [
            ("a", "A"), ("same", "No difference"), ("b", "B")]
        assert re.findall(r'data-ab-frag="(\w*)"', html) == ["A", "B"]
        text = _text(html)
        assert "Which did you prefer?" in text and "▶ A ▶ B ▶ Both again" in text
        for word in ("sinc-MG", "xtr-mp", "ours", "next one", "one before", "Better", "Worse", "12.3",
                     "Silence before", "not heard yet"):
            assert word not in text, word
    # the same two again are drawn as any step is: one more dot, no total
    assert _text(check) == _text(chain)
    dots = lambda html: (re.search(r'class="ab-dots" aria-label="([^"]+)">(.*?)</div>', html).group(1),
                         re.search(r'class="ab-dots" aria-label="([^"]+)">(.*?)</div>', html).group(2).count("<i "))
    assert dots(chain) == ("Step 2", 2) and dots(check) == ("Step 3", 3)
    assert re.findall(r'data-answer="(\w+)">([^<]+)<', pair) == [("a", "A"), ("same", "No difference"), ("b", "B")]
    assert "Round 3 · A then B" in _text(pair) and re.findall(r'data-ab-frag="(\w*)"', pair) == ["A", "B"]
    # the pair plays his own in every round: its slow start is said there
    assert "Your filter takes 12.3 s to start here" in _text(pair)


def test_the_time_getting_ready_takes_is_said_under_the_form_chosen_before_start():
    """The owner, 2026-12-10: a word before the warm-up says it takes time
    and how long — a range, rounded outward, from what the sitting reads."""
    prep = lambda **kw: {"measured": 0, "may_measure": kw.get("measured", 0), "plays": 7, "lo_s": 14,
                         "hi_s": 42, **kw}
    first, marked, ready, pending, alone, short, unseen = _ab4(
        {"screen": "open", "view": _ready(form="chain", prep=prep(measured=7, lo_s=91, hi_s=189))},
        {"screen": "open", "view": _ready(form="chain", prep=prep())},
        {"screen": "open", "view": _ready(form="chain", prep=prep(plays=0, lo_s=0, hi_s=0))},
        {"screen": "open", "view": _ready(form="chain", prep=prep(measured=7, lo_s=91, hi_s=189)),
         "local": {"form": "pair", "second": "xtr-mp"}},
        {"screen": "open", "view": _ready(prep=prep(measured=1, plays=1, lo_s=13, hi_s=27))},
        {"screen": "open", "view": _ready(second="xtr-mp", prep=prep(measured=1, plays=2, lo_s=15, hi_s=75),
                                          rate_note="HQPlayer plays this track at 352.8 kHz, not 705.6 kHz: "
                                                    "the comparison is at 352.8 kHz.")},
        # before his filter's first play the rate is the rate slot's: every one may be measured
        {"screen": "open", "view": _ready(form="chain", prep=prep(may_measure=7, hi_s=189))})
    assert "6 to hear Getting ready takes about 1 to 4 minutes: 7 filters are measured first." in _text(first)
    assert "Getting ready takes up to 4 minutes: up to 7 filters are measured first." in _text(unseen)
    chain_opt = lambda html: html[html.index('data-form="chain"'):html.index('data-form="pair"')]
    assert "Getting ready" in chain_opt(first) and "Getting ready takes under a minute." in _text(marked)
    assert "Getting ready" not in ready
    # a form or a second just tapped: the range is not the old choice's
    assert "Getting ready" not in pending and "Getting ready" not in alone
    assert "Getting ready takes up to 2 minutes: 1 filter is measured first." in _text(short)
    assert "Getting ready" not in chain_opt(short)
    assert "HQPlayer plays this track at 352.8 kHz, not 705.6 kHz: the comparison is at 352.8 kHz." in _text(short)


def test_the_warm_up_says_its_level_and_what_it_left_out_is_said_once_with_each_speed():
    """B-351 (the owner heard the warm-up on a quiet chain): the level it
    plays at is said. And what the warm-up left out of Find my filter is
    listed before the first step, each with its own measured speed and the
    line it missed, one button to begin."""
    warm = {"phase": "warming", "seq": 5, "form": "chain", "warm": {"done": 1, "of": 7}, "measuring": None,
            "fixed": False, "mute": True, "mute_db": -60.0, "say": None, "preparing": True,
            "prep": {"measured": 5, "may_measure": 5, "plays": 6, "lo_s": 67, "hi_s": 141}}
    measuring = {**warm, "warm": {"done": 0, "of": 7}}
    quiet, long, left, own, timing, tried, fixed, dropped = _ab4(
        {"screen": "warming", "view": warm},
        {"screen": "warming", "view": {**measuring, "measuring": {"done": 2, "of": 5}, "building": "long"}},
        {"screen": "warming", "view": {**measuring, "measuring": {"done": 2, "of": 5}, "building": "left"}},
        {"screen": "warming", "view": {**measuring, "measuring": {"done": 0, "of": 5}, "building": "own"}},
        # a timing play's: no speed play goes, the warm-up's count stays
        {"screen": "warming", "view": {**warm, "building": "left"}},
        {"screen": "warming", "view": {**warm, "preparing": False}},
        {"screen": "warming", "view": {**warm, "fixed": True, "mute": False, "mute_db": None}},
        {"screen": "dropped", "view": {"phase": "dropped", "seq": 9, "form": "chain", "say": None,
                                       "chain": {"to_hear": 4},
                                       "dropped": [
                                           {"name": "sinc-L", "why": "Too slow here, measured just now: 0.8×",
                                            "speed": 0.8, "line": 1.0},
                                           {"name": "ringy", "why": "Left out: it plays at 768 kHz here, and your "
                                                                    "DAC's display would show it.",
                                            "speed": None, "line": None}]}})
    assert ("HQPlayer plays at the bottom of its volume range (−60 dB) while it measures. On a quiet system "
            "you may hear it faintly.") in _text(quiet)
    # what is left of it is the range said before Start, never one figure (review round 1)
    assert "About 1 to 3 minutes left." in _text(quiet) and "about 1 min" not in quiet
    assert "Then the test begins — or, if a filter is left out here, you see which first." in _text(quiet)
    # HQPlayer answers nothing while it builds a heavy filter (the live sitting
    # of 2026-12-11): the count stays and the wait is said — then what it led
    # to, a filter never named (it may be a step's)
    assert "preparing a filter" not in quiet and "took over a minute" not in quiet
    assert all("Measuring how fast each runs here · 3 of 5" in _text(case) for case in (long, left))
    assert "HQPlayer is still preparing a filter. Some take a minute or more to start." in _text(long)
    assert ("A filter took over a minute to start here, so it is left out. The comparison goes on as soon as "
            "HQPlayer answers.") in _text(left) and "still preparing" not in left
    assert ("Your filter took over a minute to start at this setting, so nothing can be compared with it "
            "here. The comparison ends as soon as HQPlayer answers.") in _text(own)
    assert "Getting 7 filters ready · 1 of 7" in _text(timing) and "so it is left out" in _text(timing)
    # a "Try it" measures one filter: no test follows it
    assert "Then the test begins" not in tried and "minutes left" not in tried
    assert "choose the passage" not in quiet and 'data-ab="cancel"' in quiet
    assert "HQPlayer's volume is fixed" in _text(fixed).replace("&#39;", "'") and "volume range" not in fixed
    text = _text(dropped).replace("&#39;", "'")
    assert text == ("Find my filter Stop 2 filters are left out of this sitting: sinc-L Runs at 0.8× here, "
                    "measured just now; it needs 1.0×. ringy Left out: it plays at 768 kHz here, and your DAC's "
                    "display would show it. 4 to hear. Start listening")
    assert re.search(r'class="btn-primary"[^>]*data-ab="go"', dropped)


def _result(**kw):
    r = {"form": "chain", "picked": "xtr-mp", "yours": "sinc-MG", "lighter": False, "make": True,
         "keep_first": False,
         "head": "You preferred xtr-mp.", "sub": "It runs at 9.1× here; yours, sinc-MG, at 5.1×.",
         "context": "PCM 1x · 44.1 kHz → 705.6 kHz", "dropped": [],
         "heard": [{"name": "sinc-MG", "tag": "yours", "speed": 5.1},
                   {"name": "xtr-mp", "tag": "picked", "speed": 9.1, "differed": "phase"},
                   {"name": "ext2", "tag": "worse", "speed": 3.0, "differed": "cutoff"}]}
    r.update(kw)
    return {"phase": "result", "seq": 30, "form": "chain", "say": None, "result": r}


def test_the_winner_is_named_at_the_end_with_its_cost_and_is_his_only_by_his_tap():
    """The owner, 2026-12-10: nothing is said mid-sitting; at the end the
    winner is named with its cost beside his, and he chooses "Make it my
    filter" or "Keep mine". One that stands in his place on "No difference"
    alone leads with "Keep mine" (AB-4 item 4)."""
    lighter_r = _result(lighter=True, keep_first=True,
                        head="You heard no difference between yours, sinc-MG, and xtr-mp.",
                        sub="xtr-mp is lighter here: it runs at 9.1×, yours at 5.1×.")
    brk_r = _result(keep_first=True, dropped=[{"name": "long-lp", "speed": 0.7, "line": 1.0,
                                               "why": "Too slow here, measured just now: 0.7×"}])
    brk_r["phase"], brk_r["result"]["break"] = "break", True
    picked, lighter, none, made, brk, later, stopped = _ab4(
        {"screen": "chainResult", "view": _result()},
        {"screen": "chainResult", "view": lighter_r},
        {"screen": "chainResult", "view": _result(picked=None, make=False, head="Your filter stays: sinc-MG.",
                                                  sub="Nothing changed in HQPlayer · PCM 1x")},
        {"screen": "chainResult", "view": _result(make=False, made=True)},
        {"screen": "brk", "view": brk_r},
        {"screen": "chainResult", "view": _result(dropped=[{"name": "long-lp", "speed": 0.7, "line": 1.0,
                                                            "why": "Too slow here, measured just now: 0.7×"}])},
        {"screen": "chainResult", "view": _result(keep_first=True, head="So far you preferred xtr-mp.")})
    foot = lambda html: re.findall(r'<button class="([\w -]+)" type="button" data-ab="(\w+)">([^<]+)</button>',
                                   html[html.index('class="ab-foot"'):])
    assert foot(picked) == [("btn-primary", "adopt", "Make xtr-mp my filter"),
                            ("hqp-chip-btn ab-foot-chip", "close", "Keep mine")]
    text = _text(picked)
    assert text.startswith("Done You preferred xtr-mp. It runs at 9.1× here; yours, sinc-MG, at 5.1×. What you heard")
    assert "sinc-MG yours 5.1×" in text and "xtr-mp differed in phase your pick 9.1×" in text
    assert "ext2 differed in where it cuts not preferred 3.0×" in text
    assert "Nothing changed in HQPlayer: your filter stays unless you take the other one." in text
    assert foot(lighter) == [("btn-primary", "close", "Keep mine: sinc-MG"),
                             ("hqp-chip-btn ab-foot-chip", "adopt", "Take xtr-mp")]
    assert foot(none) == [("btn-primary", "close", "Done")] and "unless you take" not in none
    assert foot(made) == [("btn-primary", "close", "Done")] and "xtr-mp is your filter now." in _text(made)
    assert _text(brk).startswith("Find my filter Time for a break. The last answers are set aside. Your filter has "
                                 "not changed. You preferred xtr-mp. It runs at 9.1× here; yours, sinc-MG, at 5.1×.")
    # C4 (review round 1): cut short — a Stop, a break — his own is the default
    kept = [("btn-primary", "close", "Keep mine"), ("hqp-chip-btn ab-foot-chip", "adopt", "Make xtr-mp my filter")]
    assert foot(stopped) == kept and foot(brk) == kept
    assert _text(stopped).startswith("Done So far you preferred xtr-mp.")
    assert "Left out along the way: long-lp — Too slow here, measured just now: 0.7×" in _text(later)
    assert "Left out along the way: long-lp" in _text(brk)        # review round 2: a break says them too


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


def test_the_first_screen_says_his_filters_slow_start_for_the_pair_alone():
    """Review round 2: after a "Try it" the first screen knows his filter's
    start is slow, and said so under Find my filter too — where the long
    pause then comes before his side at every blind step, labelled by that
    sentence."""
    slow = {"own_slow": 12.3, "own_long": 7.5}
    pair, chain, tapped = _ab4(
        {"screen": "open", "view": _ready(second="xtr-mp", **slow)},
        {"screen": "open", "view": _ready(form="chain", **slow)},
        # "Two filters, blind" tapped, the view still the chain's (review round 3)
        {"screen": "open", "view": _ready(form="chain", **slow), "local": {"form": "pair", "second": "xtr-mp"}})
    assert "Your filter takes 12.3 s to start here" in _text(pair) and "pauses around it about 7.5 s" in _text(pair)
    for html in (chain, tapped):
        assert "to start here" not in _text(html) and "pauses around it" not in _text(html)


def test_the_result_of_a_sitting_hqplayer_failed_says_why_and_what_became_of_his_filter():
    """Review rounds 2 and 3: a sitting HQPlayer failed inside the test
    arrives with its result — why it stopped drawn over it, his own first —
    and one whose filter HQPlayer did not take back says that, never
    "Nothing changed in HQPlayer", and offers no pick."""
    failed = _result(keep_first=True, head="So far you preferred xtr-mp.")
    failed.update(ended="failed", say={"line": "The comparison stopped: HQPlayer refused the filter (busy)"})
    owed = _result(make=False, owed="silent", keep_first=True)
    owed.update(ended="failed", say={"line": "The comparison stopped: HQPlayer is not answering"})
    none = _result(picked=None, make=False, owed="silent", head="Nothing was preferred to your filter, sinc-MG.",
                   sub="Nothing changed in HQPlayer · PCM 1x",
                   heard=[{"name": "sinc-MG", "tag": "yours", "speed": 5.1},
                          {"name": "ext2", "tag": "worse", "speed": 3.0, "differed": "cutoff"}])
    refused = _result(make=False, owed="refused", keep_first=True)
    brk = _result(make=False, owed="silent", keep_first=True)
    brk["phase"], brk["result"]["break"] = "break", True
    left = _result(make=False, keep_first=True)
    left["phase"], left["result"]["break"], left["ended"] = "break", True, "left"
    failed_html, owed_html, none_html, refused_html, brk_html, left_html = _ab4(
        {"screen": "chainResult", "view": failed}, {"screen": "chainResult", "view": owed},
        {"screen": "chainResult", "view": none}, {"screen": "chainResult", "view": refused},
        {"screen": "brk", "view": brk}, {"screen": "brk", "view": left})
    foot = lambda html: re.findall(r'<button class="([\w -]+)" type="button" data-ab="(\w+)">([^<]+)</button>',
                                   html[html.index('class="ab-foot"'):])
    assert "The comparison stopped: HQPlayer refused the filter (busy)" in _text(failed_html)
    assert foot(failed_html)[0] == ("btn-primary", "close", "Keep mine")
    said = "HQPlayer is not answering: your filter is put back when it answers again."
    for html in (owed_html, none_html):
        assert said in _text(html) and "Nothing changed in HQPlayer" not in _text(html)
        assert foot(html) == [("btn-primary", "close", "Done")]
    # HQPlayer answered and refused it: said as that, not as silence
    assert "HQPlayer refused your filter back: check the filter in HQPlayer." in _text(refused_html)
    assert said not in _text(refused_html)
    # a break says it too (review round 4), with what was preferred so far
    assert said in _text(brk_html) and "Your filter has not changed" not in _text(brk_html)
    assert "You preferred xtr-mp." in _text(brk_html) and foot(brk_html) == [("btn-primary", "close", "Done")]
    assert "The comparison ended: HQPlayer was changed or taken elsewhere." in _text(left_html)
    assert "Your filter has not changed" not in _text(left_html)


def test_the_pairs_result_says_what_became_of_his_filter():
    """Review round 4: the pair's result was drawn by no test. Its note is
    the offer where there is one, "Yours stays." where there is none — and
    never either where his filter was not put back, or HQPlayer was taken
    elsewhere."""
    r = {"form": "pair", "head": "You picked sinc-MG 1 times, xtr-mp 3 times; no difference 0 times.",
         "verdict": "A leaning, not shown.", "winner": "xtr-mp", "make": True, "uneven": None,
         "rows": [{"name": "sinc-MG", "picks": 1, "speed": 5.1}, {"name": "xtr-mp", "picks": 3, "speed": 9.1}]}
    v = {"phase": "result", "seq": 40, "form": "pair", "second": "xtr-mp", "say": None, "ended": "stopped",
         "result": r}
    failed = {**v, "ended": "failed", "say": {"line": "The comparison stopped: HQPlayer refused the filter (busy)"}}
    offer, stays, owed, left, stopped = _ab4(
        {"screen": "pairResult", "view": v},
        {"screen": "pairResult", "view": {**v, "result": {**r, "make": False, "winner": None}}},
        {"screen": "pairResult", "view": {**failed, "result": {**r, "make": False, "owed": "silent"}}},
        {"screen": "pairResult", "view": {**v, "ended": "left", "result": {**r, "make": False}}},
        {"screen": "pairResult", "view": failed})
    adopt = 'data-ab="adopt">Make xtr-mp my filter</button>'
    assert "Your filter stays as it was unless you make the other one yours." in _text(offer) and adopt in offer
    assert "Yours stays." in _text(stays) and adopt not in stays
    assert "HQPlayer is not answering: your filter is put back when it answers again." in _text(owed)
    assert "Yours stays." not in _text(owed) and adopt not in owed
    assert "The comparison ended: HQPlayer was changed or taken elsewhere." in _text(left)
    assert "Yours stays." not in _text(left) and adopt not in left
    assert "The comparison stopped: HQPlayer refused the filter (busy)" in _text(stopped) and adopt in stopped


_RUN_BAR = r"""
const fs = require('node:fs');
const shell = fs.readFileSync(process.argv[process.argv.length - 2], 'utf8');
const cut = (from, to) => {
  const a = shell.indexOf(from), b = shell.indexOf(to, a);
  if (a < 0 || b < 0) throw new Error('marker not found: ' + (a < 0 ? from : to));
  return shell.slice(a, b);
};
let now = 0;
const performance = { now: () => now };
eval(cut('  // How far this page', '  function abDraw'));
const ab = { sounding: null, soundSeq: -1, sound: null, apart: null, heard: [] };
const out = [];
for (const [at, said, asked] of JSON.parse(process.argv[process.argv.length - 1])) {
  now = at;
  if (said) abSound(ab, said, at, asked == null ? undefined : asked);
  out.push(ab.sound ? [ab.sound.play, +abShare(ab, ab.sound).toFixed(4)] : null);
}
console.log(JSON.stringify(out));
"""


def _bar(*steps):
    """The bar under the sheet's own words: [(the page's clock, ms; what
    came then, or None: a frame; when it was asked for)]. The play and the
    share of it drawn at each."""
    out = subprocess.run([NODE, "-e", _RUN_BAR, str(REPO_ROOT / "backend" / "static" / "app-shell.js"),
                          json.dumps(steps)], capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def _says(seq, clock_s, play=None, at_s=None, which="A"):
    return {"seq": seq, "clock_s": clock_s,
            "sounding": None if play is None else {"which": which, "play": play, "at_s": at_s, "length_s": 10}}


def test_the_bar_stands_where_the_sound_is_whenever_what_says_it_came():
    """AB-BAR-1 (2026-12-26). The page's clock runs 5000 ms ahead of the
    sitting's; the sound left the output at 100.0 s there, 105000 here. A
    status 300 ms late, then a view asked for and answered in 400 ms: the
    bar is off by the way's half at most, and by nothing where an earlier
    view already said how far apart the clocks are."""
    # a sheet opened in the middle of a fragment (its view alone, 100 ms on the way each way)
    assert _bar([107100, _says(4, 102.0, 1, 100.0), 106900]) == [[1, 0.21]]
    # the status alone: late by its own way, never by more; the view after it mends that
    late, mended = _bar([105300, _says(4, 100.0, 1, 100.0), None], [105700, _says(4, 100.5, 1, 100.0), 105300])
    assert late == [1, 0.0] and mended == [1, 0.07]
    # clocks known from before: a status 600 ms late still stands on the sound
    known = [104000, _says(3, 99.0), 104000]
    assert _bar(known, [106600, _says(4, 101.0, 1, 100.0), None])[1] == [1, 0.16]


def test_the_bar_never_goes_back_and_two_plays_alike_are_two():
    known = [104000, _says(3, 99.0), 104000]
    first, frame, moved, over, again, old, gone = _bar(
        known, [106000, _says(4, 101.0, 1, 100.0), None], [108000, None, None],
        [108000, _says(5, 103.0, 1, 100.5), None],       # said to have begun later: the bar stays where it was
        [116000, None, None],
        [120500, _says(6, 115.5, 2, 115.0), None],       # the same side again, alike but for its number
        [120600, _says(5, 103.0, 1, 100.0), 107900],     # an older view landing late changes nothing
        [131000, _says(7, 126.0), 131000])[1:]
    assert first == [1, 0.1] and frame == [1, 0.3] and moved == [1, 0.3] and over == [1, 1.0]
    assert again == [2, 0.05] and old == [2, 0.06] and gone is None


def test_a_play_said_again_with_a_truer_moment_moves_its_bar():
    """AB-DELAY-1: Status gave the output delay of the filter before at the
    play's start, 2.3 s more than its own (2026-12-27: the bar that late
    through the whole play). Said again, the
    bar goes where the sound is — and one said too early waits for it."""
    known = [104000, _says(3, 99.0), 104000]
    late, mended, on = _bar(known, [105500, _says(4, 100.5, 1, 102.3), None],
                            [106500, _says(5, 101.5, 1, 100.0), None], [109000, None, None])[1:]
    assert late == [1, 0.0] and mended == [1, 0.15] and on == [1, 0.4]
    early, waits, there = _bar(known, [106000, _says(4, 101.0, 1, 100.0), None],
                               [106200, _says(5, 101.2, 1, 102.3), None], [109300, None, None])[1:]
    assert early == [1, 0.1] and waits == [1, 0.1] and there == [1, 0.2]


def test_a_page_whose_clock_parted_from_the_nodes_believes_the_reading_at_hand():
    """The laptop slept, or the two clocks run at different rates: what an
    earlier reading bounded no longer holds."""
    known = [104000, _says(3, 99.0), 104000]
    # the page's clock stood still for 60 s
    assert _bar(known, [47000, _says(4, 102.0, 1, 100.0), 47000])[1] == [1, 0.2]
