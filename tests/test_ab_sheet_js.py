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
