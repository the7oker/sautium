"""This machine › Background work, as app-shell.js draws it (BG-ROWS-1, the
owner's word of 2026-12-11: the Last.fm row did not say it is a quota, and
the text embeddings had no figures there).

- The Last.fm row says it is an allowance: the owner's share of what the
  network's key may ask in 32 days, what counts against it and what has a
  share of its own, and when room comes back — a refusal's time, by whose
  refusal it was (the share's, the first week's, the network's); the whole
  of it used, some back as the others' requests age out and all at the
  start over; the background's part (its number) used and when it asks
  again; or when the count starts over — from lastfm.share()'s word.
- The text embeddings: per kind, what is embedded and what waits, as the
  loop counted them; where the text model does not run here, why — never a
  count that cannot move.
- The process's totals say they are the process's.

The functions run as written in Node; skipped where Node is not."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SHELL = Path(__file__).resolve().parent.parent / "backend" / "static" / "app-shell.js"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")


def _js(*names: str) -> str:
    src = SHELL.read_text(encoding="utf-8")
    out = []
    for name in names:
        found = re.search(rf"\n  function {name}\(.*?\) \{{\n.*?\n  \}}\n", src, re.S) \
            or re.search(rf"\n  const {name} = .*?;\n", src, re.S)
        assert found, name
        out.append(found.group(0))
    return "".join(out)


_HEAD = r"""
'use strict';
const notices = { list: () => [], get: () => null };
const fmtUntil = iso => iso ? `on ${iso.slice(5, 10)} at <span class="num">12:00</span>` : 'soon';
const fmtRelative = () => '9 min ago';
const fmtNum = n => Number(n || 0).toLocaleString('en-US').replace(/,/g, ' ');
"""


def _run(body: str, *names: str):
    js = _HEAD + _js("escapeHtml", *names) + "const escapeProfileHtml = escapeHtml;\n" + body
    out = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    # the text a person reads: rows apart, and a time's span ending before its full stop
    return {k: re.sub(r" ([.,])", r"\1", re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", v))).strip()
            for k, v in json.loads(out.stdout).items()}


SHARE = "_lastfmShareRows"


def _share(cases):
    body = "process.stdout.write(JSON.stringify({%s}));" % ", ".join(
        f"{k}: {SHARE}({json.dumps(m)}, {json.dumps(on)})" for k, (m, on) in cases.items())
    return _run(body, SHARE)


def _word(spent, renews_at, **flags):
    return {"spent": spent, "share": 500, "background_share": 350, "frees_at": None, "refusal": None,
            "renews_at": renews_at, "moves_at": None, "background_spent": False, "spent_all": False, **flags}


def test_the_lastfm_row_says_it_is_an_allowance_what_counts_and_when_it_starts_over():
    said = _share({
        "fresh": (_word(0, "2026-12-12T00:00:00+00:00"), True),
        "used": (_word(12, "2027-01-03T08:00:00+00:00"), True),
        "started_over": (_word(0, None), True),
        "none": (None, True),
    })
    assert said["none"] == ""
    for state in ("fresh", "used", "started_over"):
        line = said[state]
        assert "Last.fm allowance" in line
        assert ("Your share of the requests Sautium's Last.fm key may make in 32 days: artist bios, "
                "tags, similar artists and genre texts, fetched in the background or when Sautium shows "
                "them to you.") in line
        assert ("Scrobbles, now playing, the history import and connecting your account have shares of "
                "their own.") in line
    for state in ("fresh", "started_over"):
        assert said[state].endswith("0 of 500 used Your share of the requests Sautium's Last.fm key "
                                    "may make in 32 days: artist bios, tags, similar artists and genre texts, "
                                    "fetched in the background or when Sautium shows them to you. "
                                    "Scrobbles, now playing, the history import and connecting your account "
                                    "have shares of their own.")
    assert "12 of 500 used" in said["used"] and said["used"].endswith("It starts over on 01-03 at 12:00.")


def test_a_spent_share_says_when_room_comes_back():
    renews = "2026-12-20T00:00:00+00:00"
    said = _share({
        "refused": (_word(500, None, frees_at="2026-12-14T00:00:00+00:00", refusal="share",
                          background_spent=True, spent_all=True), True),
        "first_week": (_word(3, None, frees_at="2026-12-14T00:00:00+00:00", refusal="first_week",
                             background_spent=True, spent_all=True), True),
        "network": (_word(0, None, frees_at="2026-12-14T00:00:00+00:00", refusal="network",
                          background_spent=True, spent_all=True), True),
        "all_used": (_word(500, renews, background_spent=True, spent_all=True), True),
        "all_used_moves": (_word(500, renews, moves_at="2026-12-15T00:00:00+00:00",
                                 background_spent=True, spent_all=True), True),
        "all_used_off": (_word(500, renews, background_spent=True, spent_all=True), False),
        "aged_out": (_word(500, renews), True),
        "background": (_word(350, renews, background_spent=True), True),
        "switch_off": (_word(350, renews, background_spent=True), False),
    })
    # each refusal names the lane refused — the lookups — never Sautium's requests as a whole
    assert said["refused"].endswith("Your share is all used: descriptions come again on 12-14 at 12:00.")
    assert "500 of 500 used" in said["refused"] and "background stops" not in said["refused"]
    assert said["first_week"].endswith("Nodes in their first week share half of Sautium's lookups, and that "
                                       "half is used: descriptions come again on 12-14 at 12:00.")
    assert "3 of 500 used" in said["first_week"]
    assert said["network"].endswith("Every node's lookups together are used for now: descriptions come "
                                    "again on 12-14 at 12:00.")
    for kind in ("refused", "first_week", "network"):
        refusal = said[kind].split("have shares of their own. ", 1)[1]
        assert "requests" not in refusal and "Last.fm" not in refusal
    # the whole share used with no refusal: a page asks no more either, whatever the switch
    for state in ("all_used", "all_used_off"):
        assert said[state].endswith("Your share is all used: descriptions come again on 12-20 at 12:00.")
    assert said["all_used_moves"].endswith("Your share is all used: some comes back on 12-15 at 12:00, as other "
                                           "nodes' requests age out, and all of it on 12-20 at 12:00.")
    # moves_at passed: the next ask learns the new share, and the start over still stands
    assert said["aged_out"].endswith("It starts over on 12-20 at 12:00.")
    assert said["background"].endswith("The background stops at 350 of it, and that is reached: descriptions "
                                       "now come when Sautium shows them to you, and from the background again "
                                       "on 12-20 at 12:00.")
    # the switch off: the background asks nothing, and the count's start over is what the row can say
    assert "background stops" not in said["switch_off"]
    assert said["switch_off"].endswith("It starts over on 12-20 at 12:00.")


COVERAGE = {"tracks": {"embedded": 38300, "waiting": 19}, "lyrics": {"embedded": 26884, "waiting": 0},
            "bios": {"embedded": 0, "waiting": 32462}, "genres": {"embedded": 0, "waiting": 0}}


def _coverage(cases):
    body = "process.stdout.write(JSON.stringify({%s}));" % ", ".join(
        f"{k}: _textCoverageRows({json.dumps(s)}, {json.dumps(on)})" for k, (s, on) in cases.items())
    return _run(body, "TEXT_COVERAGE_KINDS", "_textCoverageValue", "_textCoverageRows")


def test_the_text_embeddings_say_per_kind_what_is_embedded_and_what_waits():
    said = _coverage({
        "counted": ({"text_model": "on", "coverage": COVERAGE}, True),
        "not_yet": ({"text_model": "on", "coverage": None}, True),
        "coming": ({"text_model": "coming", "coverage": None}, True),
        "switch_off": ({"text_model": "on", "coverage": COVERAGE}, False),
    })
    line = said["counted"]
    assert line.startswith("Text embeddings What search by words reads, made on this machine. Track details")
    assert "Track details 38 300 embedded · 19 waiting" in line
    assert "Lyrics All 26 884 embedded" in line
    assert "Artist bios 0 embedded · 32 462 waiting" in line
    assert "Genre descriptions Nothing to embed" in line
    # nothing counted yet — the loop's first pass under way, or the models still on their way in
    # (B-556) —: the rows in their places, a dash each; the switch off: no rows
    assert said["not_yet"] == said["coming"] == (
        "Text embeddings What search by words reads, made on this machine. "
        "Track details — Lyrics — Artist bios — Genre descriptions —")
    assert said["switch_off"] == ""


def test_where_the_text_model_does_not_run_the_rows_say_so_and_count_nothing():
    said = _coverage({
        "off": ({"text_model": "off", "coverage": None}, True),
        "absent": ({"text_model": "absent", "coverage": None}, True),
    })
    assert said["off"] == "Text embeddings are not made here: AI models are off on this machine (AI models, above)."
    assert said["absent"] == ("Text embeddings are not made here: the AI models do not run on this machine "
                              "(AI models, above).")


def test_the_totals_say_they_are_the_processes_and_leave_the_embeddings_to_their_rows():
    body = """process.stdout.write(JSON.stringify({
      some: _bgEnrichStatusLine({ current_step: 'idle', last_run_at: 'x', totals: { lyrics: 4, discography: 16 } }, true),
      none: _bgEnrichStatusLine({ current_step: 'idle', last_run_at: 'x', totals: {} }, true),
    }));"""
    said = _run(body, "noticeStrikes", "_cooldownLine", "_bgPauseLines", "_bgEnrichStatusLine")
    assert said["some"] == "Idle · last batch 9 min ago Since Sautium started: 4 lyrics, 16 albums found"
    assert said["none"] == "Idle · last batch 9 min ago Nothing new since Sautium started"
    src = SHELL.read_text(encoding="utf-8")
    assert "totals.embeddings" not in src


def test_the_wait_after_the_music_says_its_choice_and_what_it_delays():
    """LISTEN-YIELD-2 (B-417): the row under the status line names the
    person's choice (the profile's until set), the line under it what waits
    and what does not."""
    body = "process.stdout.write(JSON.stringify({%s}));" % ", ".join(
        f"m{m}: _afterMusicRows({{after_music_min: {m}}})" for m in (0, 10, 30, 60))
    said = _run("const PROFILE_ICONS = { chev: '' };\n" + body,
                "AFTER_MUSIC_OPTIONS", "AFTER_MUSIC_LINE", "_afterMusicRows")
    assert [said[f"m{m}"].split(" Background AI work")[0] for m in (0, 10, 30, 60)] == [
        "Wait after the music At once", "Wait after the music 10 min",
        "Wait after the music 30 min", "Wait after the music 1 hour"]
    assert said["m30"].endswith(
        "Background AI work on this machine starts this long after HQPlayer here pauses or stops, so a "
        "short pause starts nothing heavy. Downloads and signing are not delayed.")
