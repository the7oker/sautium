"""The HQPlayer playback trace's rules (backend/playback/hqp_diagnostics.py):
the verdict on recorded traces — every cause, and the normal plays that a
naive order would misread — the failing run behind the notice, the rings'
sizes, redaction on the way out, and HQPlayer's own log read and classified
(lines as the maintainer's Desktop 5/6 and Embedded installations print them)."""

import json
import logging
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import pytest  # noqa: E402

from config import settings  # noqa: E402
from hqplayer_client import CommandOutcome, HQPlayerClient, redact_path, redact_uri  # noqa: E402
from playback import hqp_diagnostics as diag  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"
TRACES = sorted((FIXTURES / "hqp_traces").glob("*.json"))


@pytest.fixture
def fresh():
    with diag._lock:
        diag._ring.clear()
        diag._ledger.clear()
        diag._by_slot.clear()
    diag._run_key = None
    yield
    with diag._lock:
        diag._ring.clear()
    diag._run_key = None


@pytest.fixture(autouse=True)
def no_follower_left():
    """A log's follower wakes the poller as its last act, and its test goes
    on at that: the next one's advance found it alive and was not followed."""
    yield
    if diag._follower is not None:
        diag._follower.stop()
        assert _wait(lambda: not diag._follower.alive())


# -- the verdict ----------------------------------------------------------------------

@pytest.mark.parametrize("path", TRACES, ids=lambda p: p.stem)
def test_recorded_traces_get_their_verdict(path):
    case = json.loads(path.read_text(encoding="utf-8"))
    v = diag.verdict(case["facts"], case.get("hqp_log"))
    assert v["code"] == case["expect"], case["note"]
    assert v["title"] and v["sentence"]


def _trace(name):
    return json.loads((FIXTURES / "hqp_traces" / f"{name}.json").read_text(encoding="utf-8"))["facts"]


def test_the_stop_after_a_dsp_change_elsewhere_is_the_owners():
    assert diag._dsp_changed(_trace("played_then_dsp_change_elsewhere")["ticks"])
    # Before a track loads, the previous one's rate shows: not a change.
    ticks = _trace("played_stream")["ticks"]
    first = {**ticks[0], "track": 0, "length": 0.0, "rate": 24576000}
    assert not diag._dsp_changed([first, *ticks])


def test_every_cause_is_recorded():
    codes = {json.loads(p.read_text(encoding="utf-8"))["expect"] for p in TRACES}
    assert codes == {"unreachable", "played", "too_slow", "proxy_error", "no_fetch",
                     "rejected", "external", "not_played", "rate_refused", "unknown", "interrupted",
                     "other_stopped"}


def test_a_take_back_another_controller_stopped_is_its_stop_not_hqplayers_refusal():
    """ROON-COEX §6.2 P6: a play press made while another controller held
    HQPlayer, stopped by a Stop the node did not send before its entry played
    — that controller's Stop (Roon's, 5 s after its Pause), never "HQPlayer
    could not play it". What explains the stop otherwise keeps its verdict: a
    cause in HQPlayer's log, a newer intent of the node's, a Stop of the
    node's own after its start, a refusal in HQPlayer's answers — and a press
    made with no other controller holding HQPlayer is HQPlayer's stop as ever."""
    f = _trace("other_stopped_take_back")
    v = diag.verdict(f)
    assert (v["code"], v["title"]) == ("other_stopped", "Another app stopped HQPlayer")
    assert v["sentence"] and v["next"] and "dsp" not in v
    named = {"cause": {"code": "no_output_rate", "sentence": "",
                       "line": "& 2026/11/10 12:53:45 No suitable output rate for 44100, stop"}}
    assert diag.verdict(f, named)["code"] != "other_stopped"
    assert diag.verdict({**f, "end": "owner"})["code"] == "interrupted"
    assert diag.verdict({k: v for k, v in f.items() if k != "taken_back"})["code"] == "not_played"
    ours = {"ts": f["ticks"][-1]["ts"] - 0.5, "command": "Stop", "result": "OK", "message": "", "attributes": {}}
    assert diag.verdict({**f, "steps": [*f["steps"], ours]})["code"] != "other_stopped"
    refused = {**f["steps"][-1], "ts": 1000.35, "result": "Error", "message": "Empty transport"}
    assert diag.verdict({**f, "steps": [*f["steps"], refused]})["code"] == "rejected"
    # a log read that names no cause leaves it the other app's (the re-judging after the read)
    assert diag.verdict(f, {"cause": None, "lines": ["& 2026/11/10 12:53:46 Stop..."]})["code"] == "other_stopped"


def test_a_take_back_keeps_the_verdict_the_nodes_own_evidence_gives():
    """Review round 1's L1 and pins: the other app's Stop is said only where
    nothing the node holds explains the stop. HQPlayer never asked the media
    server for the stream in the whole window watched — it asks at the Play —
    is no_fetch still; the rate check naming why the start stopped, without a
    hedge, is HQPlayer's refusal (rate_refused); an add HQPlayer refused, an
    entry it did not keep, HQPlayer playing at the latest tick — each keeps
    its own verdict."""
    held = {"taken_back": True, "held_paused": True}
    fetch = _trace("no_fetch_stream")
    assert diag.verdict(fetch)["code"] == diag.verdict({**fetch, **held})["code"] == "no_fetch"
    rate = _trace("rate_refused_filter")
    assert diag.verdict(rate)["code"] == diag.verdict({**rate, **held})["code"] == "rate_refused"
    f = _trace("other_stopped_take_back")
    refused_add = {**f, "handover": {**f["handover"], "ok": False, "result": "Error",
                                     "message": "Unable to open file"}, "playlist": None}
    assert diag.verdict(refused_add)["code"] == "rejected"
    assert diag.verdict({**f, "playlist": {**f["playlist"], "expected_present": False}})["code"] == "rejected"
    playing = {**f, "ticks": [*f["ticks"], {**f["ticks"][1], "ts": f["ticks"][-1]["ts"] + 1.0}]}
    assert diag.verdict(playing)["code"] != "other_stopped"


def test_a_take_back_hqplayer_stopped_at_once_from_a_playing_controller_is_no_ones_stop():
    """Review round 2's L2: the other app's own Stop follows its Pause (Roon's,
    5 s after it). A take-back from a controller that held HQPlayer playing,
    which HQPlayer stopped before it ever played the start, is no Stop of
    anyone's — HQPlayer's own verdict (not_played), one PLAYING answer at
    0 s among it (a start HQPlayer refuses may say it once); from one that
    held it paused, or one whose audio left before it stopped, the other
    app's."""
    paused = _trace("other_stopped_take_back")                         # P6 live: Roon's Pause 2 s before
    f = {k: v for k, v in paused.items() if k != "held_paused"}          # held playing
    never = {**f, "ticks": [t for t in f["ticks"] if t["state"] != "playing"]}
    assert diag.verdict(never)["code"] == "not_played"
    assert diag.verdict({**never, "held_paused": True})["code"] == "other_stopped"
    assert diag.verdict(paused)["code"] == "other_stopped"
    # review round 3's M1: one PLAYING answer at 0 s, then stopped, with no Stop due — a refused start's shape
    assert diag.verdict(f)["code"] == "not_played"
    played = {**f, "ticks": [*f["ticks"][:2], {**f["ticks"][1], "ts": f["ticks"][1]["ts"] + 0.5, "position": 1.5},
                             *f["ticks"][2:]]}
    assert diag.verdict(played)["code"] == "other_stopped"


def test_a_start_another_controller_stopped_is_no_failure_of_the_output(fresh):
    """Three take-backs in a row that another controller stopped (other_stopped)
    are no dead output: passed over as an interrupted attempt is, they make
    no failing run, nor break one."""
    f = _trace("other_stopped_take_back")
    for _ in range(3):
        diag.close(diag.Attempt(intent="rebuild", taken_back=True), f)
    assert diag.failing_run() is None
    played = _trace("not_played_stream")
    for i in range(4):
        diag.close(diag.Attempt(intent="select"), played if i != 2 else f)
    run = diag.failing_run()
    assert run is not None and (run["code"], run["count"]) == ("not_played", 3)


def _case(name):
    return json.loads((FIXTURES / "hqp_traces" / f"{name}.json").read_text(encoding="utf-8"))


def test_a_refused_rate_names_the_filter_or_the_modulator_with_their_fixes():
    v = diag.verdict(_trace("rate_refused_filter"))
    assert (v["title"], v["cause"]) == ("HQPlayer refused the rate combination", "filter")
    assert v["sentence"] == ("HQPlayer describes demo-sinc-a as 2^x up: 768 kHz is no power-of-two multiple "
                             "of 44.1 kHz, and HQPlayer stopped on this track.")
    assert v["next"] == ("Pick a filter HQPlayer describes as Any, or turn on adaptive output rate in "
                         "HQPlayer's own settings (Output), or pick 705.6 kHz.")
    assert v["dsp"] == "PCM · demo-sinc-a · TPDF · 768 kHz"
    m = diag.verdict(_trace("rate_refused_modulator"))
    assert (m["cause"], m["next"]) == ("modulator", "Pick another modulator, or another output rate.")
    assert m["sentence"] == ("HQPlayer refused DMX7 512+fs at DSD256 (48k) on engine 9.4.1, and it stopped on "
                             "this 48 kHz track.")


def test_the_verdict_names_a_rate_to_pick_only_when_every_track_still_to_play_is_refused():
    facts = _trace("rate_refused_filter")                   # 44.1 kHz tracks only, from the refused one on
    fix = ("Pick a filter HQPlayer describes as Any, or turn on adaptive output rate in HQPlayer's own "
           "settings (Output)")
    assert diag.verdict(facts)["next"] == fix + ", or pick 705.6 kHz."
    # 48 kHz tracks after it reach 768 kHz, and would not reach 705.6 kHz: no rate named
    mixed = {**facts, "rate": {**facts["rate"], "queue": {"44100": 1, "48000": 2}}}
    assert diag.verdict(mixed)["next"] == fix + "."
    # the queue's rates not read: none named either
    unread = {**facts, "rate": {**facts["rate"], "queue": None}}
    assert diag.verdict(unread)["next"] == fix + "."


def test_only_a_claim_without_a_hedge_closes_an_attempt_at_its_first_stop():
    rate = _trace("rate_refused_filter")["rate"]              # the adaptive output rate read: not checked
    assert diag.names_cause(rate)
    # not known, as for an HQPlayer elsewhere: HQPlayer may yet pick a rate the filter reaches
    assert not diag.names_cause({**rate, "inputs": {**rate["inputs"], "adaptive": None}})


def test_a_file_beside_our_entry_makes_no_other_controller_of_our_own_refused_track():
    """BACKLOG B-83 (ROON-COEX-4 §12.6, open item 3): HQPlayer's refusal of
    our own next track at an advance, its playlist holding a file the node
    never gave beside our entries (one added in HQPlayer's own window), is
    HQPlayer's refusal — never "another controller is driving HQPlayer".
    The playlist of another controller, where nothing tells our entry stands
    at the slot, still is."""
    for name in ("rate_refused_advance", "rate_refused_filter"):
        facts = _trace(name)
        assert facts["playlist"]["at_slot_ours"] and diag.verdict(facts)["code"] == "rate_refused"
        beside = {**facts, "playlist": {**facts["playlist"], "foreign": 1}}
        assert diag.verdict(beside)["code"] == "rate_refused", diag.verdict(beside)
        theirs = {**facts, "playlist": {**facts["playlist"], "foreign": 1, "at_slot": None,
                                        "at_slot_ours": False, "at_slot_expected": False}}
        assert diag.verdict(theirs)["code"] == "external", diag.verdict(theirs)


def test_hqplayers_line_is_quoted_and_alone_names_nothing():
    line_only = _case("rate_refused_line_only")
    # without the log the rule names nothing: no cause, as before
    assert diag.verdict(line_only["facts"])["code"] == "not_played"
    v = diag.verdict(line_only["facts"], line_only["hqp_log"])
    assert (v["code"], v["cause"]) == ("rate_refused", "line")
    assert v["sentence"] == ("HQPlayer stopped on it: “Requested filter not possible with this rate combination "
                             "48000/12288000, stop”.")
    assert v["next"] == "Pick another filter, modulator or output rate."
    # the rule's cause with the log: the line beside it
    v = diag.verdict(_trace("rate_refused_filter"), line_only["hqp_log"])
    assert v["sentence"].endswith("HQPlayer's log: “Requested filter not possible with this rate combination "
                                  "48000/12288000, stop”.")
    # a source no file row gave: the line's
    facts = {**line_only["facts"], "rate": {**line_only["facts"]["rate"], "source": None}}
    assert diag.verdict(facts, line_only["hqp_log"])["code"] == "rate_refused"


def test_the_log_read_after_the_close_judges_the_attempt_again(fresh):
    line_only = _case("rate_refused_line_only")
    a = diag.Attempt(intent="replace", slot=1)
    diag.close(a, line_only["facts"])
    assert a.verdict["code"] == "not_played"
    diag.attach_log(a, line_only["hqp_log"])
    assert a.verdict["code"] == "rate_refused" and a.hqp_log is line_only["hqp_log"]
    # a verdict with a cause of its own is left as it was
    played = diag.Attempt(intent="select", slot=3)
    diag.close(played, _trace("played_ran_out"))
    diag.attach_log(played, line_only["hqp_log"])
    assert played.verdict["code"] == "played"


class _Watched:
    """The module's lock, saying when a caller had to wait for it."""

    def __init__(self, lock):
        self._lock, self.waited = lock, threading.Event()

    def __enter__(self):
        if not self._lock.acquire(blocking=False):
            self.waited.set()
            self._lock.acquire()
        return self

    def __exit__(self, *exc):
        self._lock.release()


def test_a_late_start_while_the_log_is_judged_stays_played(fresh, monkeypatch):
    """B-9: HQPlayer starts an advance's entry after its deadline judged it
    (late_start: `played`, cleared) while the log read after the close is
    being judged again. The log's verdict never goes back over `played`: the
    read, the judgment and the write are one moment under the lock, and the
    late start is judged after it. A cleared attempt is not judged again."""
    case = _case("rate_refused_line_only")
    facts = {**case["facts"], "generation": 3}
    a = diag.advance(0, 7, 1.0, facts["t0"], facts["t0"])
    diag.close(a, facts)
    assert a.verdict["code"] == "not_played"
    watched = _Watched(diag._lock)
    monkeypatch.setattr(diag, "_lock", watched)
    judge, starts = diag.verdict, []
    tick = {"state": "playing", "serial": 7, "position": 3.0, "ts": facts["t0"] + 5.0}

    def judged_as_it_starts(f, log=None):
        # the start lands now: done, or waiting for the lock the judgment holds
        start = threading.Thread(target=diag.late_start, args=(tick, 3))
        starts.append(start)
        start.start()
        assert _wait(lambda: not start.is_alive() or watched.waited.is_set())
        return judge(f, log)

    monkeypatch.setattr(diag, "verdict", judged_as_it_starts)
    diag.attach_log(a, case["hqp_log"])
    starts[0].join(5)
    assert not starts[0].is_alive()
    assert (a.verdict["code"], a.cleared) == ("played", True)
    assert a.hqp_log is case["hqp_log"]
    # a failure HQPlayer has since played past: its log is the sheet's alone
    monkeypatch.setattr(diag, "verdict", judge)
    b = diag.Attempt(intent="replace", slot=1)
    diag.close(b, case["facts"])
    diag.note_playing(1, case["facts"]["generation"])
    assert (b.verdict["code"], b.cleared) == ("not_played", True)
    assert diag.attach_log(b, case["hqp_log"]) is False
    assert b.verdict["code"] == "not_played" and b.hqp_log is case["hqp_log"]


def test_the_logs_cause_names_neither_the_filter_nor_the_modulator():
    line = "E 2001/05/06 10:00:01 Requested filter not possible with this rate combination 48000/12288000, stop"
    assert diag.classify([line])["sentence"] == "HQPlayer refused this rate combination."


# A DSD64 track in PCM mode at 88.2 kHz, refused after its filter built, as
# Desktop 6.2.4 logs it: the rate the engine took in, its stop
_DSD_ADD = "I 2001/05/06 10:00:00 AddURI(): file:///E:/Music/D/01.dsf"
_DSD_REFUSED = [_DSD_ADD, "& 2001/05/06 10:00:01 Play (1/0)",
                "  2001/05/06 10:00:01 SDM conversion parameters (8, 12)",
                "  2001/05/06 10:00:01 Rate: 176400, block size: 8192, frame size: 32768",
                "  2001/05/06 10:00:01 Playback engine ratio: 0.5",
                "  2001/05/06 10:00:01 Filter: medium sinc (low)",
                "! 2001/05/06 10:00:01 clHQPlayerEngine::Execute(): lInRate > lOutRate",
                "  2001/05/06 10:00:01 Stop request (reset)"]


def test_both_of_hqplayers_refusals_are_one_cause_with_the_rate_its_engine_took_in():
    cause = diag.classify(_DSD_REFUSED, "file:///E:/Music/D/01.dsf")
    assert (cause["code"], cause["rate_in"], cause["line"]) == ("rate_filter", 176400, _DSD_REFUSED[6])
    assert cause["sentence"] == "HQPlayer refused this rate combination."
    # the line before the engine starts names the rate itself
    line = "E 2001/05/06 10:00:01 Requested filter not possible with this rate combination 176400/88200, stop"
    assert diag.classify([_DSD_ADD, line], "file:///E:/Music/D/01.dsf")["rate_in"] == 176400
    # a rate the engine took in before the track's add is another play's
    earlier = ["  2001/05/06 09:59:00 Rate: 96000, block size: 10240, frame size: 1280", _DSD_ADD, _DSD_REFUSED[6]]
    assert diag.classify(earlier, "file:///E:/Music/D/01.dsf")["rate_in"] is None
    # no line names the file: the newest cause, and the rate taken in just before it
    assert diag.classify(_DSD_REFUSED[1:])["rate_in"] == 176400


def test_a_refused_rate_is_the_newest_plays_after_the_add_with_that_plays_rate():
    # a queue handed over at once: both adds, then the PCM track's refused play, then the DSD track's
    pcm_add = "I 2001/05/06 10:00:00 AddURI(): file:///E:/Music/D/02.flac"
    lines = [_DSD_ADD, pcm_add, "& 2001/05/06 10:00:01 Play (2/0)",
             "  2001/05/06 10:00:01 Rate: 88200, block size: 4704, frame size: 588",
             "E 2001/05/06 10:00:01 Requested filter not possible with this rate combination 88200/44100, stop",
             *_DSD_REFUSED[1:]]
    cause = diag.classify(lines, "file:///E:/Music/D/01.dsf")
    assert (cause["line"], cause["rate_in"]) == (_DSD_REFUSED[6], 176400)
    # the PCM track's own, read when it stopped: its line and its rate
    assert diag.classify(lines[:5], "file:///E:/Music/D/02.flac")["rate_in"] == 88200
    # a refusal before the engine starts that names no rates: no "Rate:" line is its
    bare = [_DSD_ADD, "  2001/05/06 10:00:01 Rate: 96000, block size: 10240, frame size: 1280",
            "E 2001/05/06 10:00:01 Requested filter not possible with this rate combination, stop"]
    assert diag.classify(bare, "file:///E:/Music/D/01.dsf")["rate_in"] is None


def _dsd(out=88200, filter=("sinc-medium", "Any", True), mode="pcm", measured="6.2.4"):
    """rate_refused_filter's trace, its track a DSD64 one HQPlayer reported as such."""
    facts = _trace("rate_refused_filter")
    rate = facts["rate"]
    inputs = {**rate["inputs"], "mode": mode, "rate": out, "measured": measured,
              "filter": dict(zip(("name", "ratio", "up"), filter))}
    return {**facts, "rate": {**rate, "inputs": inputs, "source": 2822400, "dsd": True, "queue": {"44100": 1}}}


def test_a_dsd_track_is_judged_by_the_rate_hqplayers_log_names_never_its_own():
    facts, log = _dsd(), {"cause": diag.classify(_DSD_REFUSED, "file:///E:/Music/D/01.dsf")}
    # by its own 2.8 MHz every "up" filter would read as one that stops, or may, at any PCM rate: nothing until the
    # log names the rate
    assert not diag.names_cause(facts["rate"])
    assert diag.verdict(facts)["code"] == "not_played"
    v = diag.verdict(facts, log)
    assert (v["code"], v["cause"]) == ("rate_refused", "filter")
    assert v["sentence"] == (
        "HQPlayer describes sinc-medium as Any up: 88.2 kHz is under the 176.4 kHz HQPlayer converted this DSD64 "
        "track to, and HQPlayer stopped on this track. HQPlayer's log: “clHQPlayerEngine::Execute(): lInRate > "
        "lOutRate”.")
    assert v["next"] == ("Filters described with “up” are made for upsampling, not for decimation: pick one HQPlayer "
                         "describes without “up”, or as the output rate twice 176.4 kHz or a higher power-of-two "
                         "multiple of it.")
    # above the rate it took in, nothing the rule names: HQPlayer's line alone
    assert diag.verdict(_dsd(out=352800), log)["cause"] == "line"
    # in SDM mode nothing was measured of a DSD track: the line alone
    assert diag.verdict(_dsd(mode="sdm"), log)["cause"] == "line"
    # the log's other line: its first number is that rate
    other = {"cause": diag.classify([_DSD_ADD, "E 2001/05/06 10:00:01 Requested filter not possible with this rate "
                                               "combination 176400/88200, stop"], "file:///E:/Music/D/01.dsf")}
    v = diag.verdict(_dsd(filter=("closed-form", "2^x", True)), other)
    assert v["sentence"].startswith("HQPlayer describes closed-form as 2^x up: 88.2 kHz is under the 176.4 kHz "
                                    "HQPlayer converted this DSD64 track to")


def test_the_rate_a_dsd_track_reached_the_filter_at_is_the_logs_never_a_ratio_assumed():
    # another conversion setting, another rate taken in: 352.8 kHz for the same DSD64 track
    took = [line.replace("Rate: 176400", "Rate: 352800") for line in _DSD_REFUSED]
    log = {"cause": diag.classify(took, "file:///E:/Music/D/01.dsf")}
    assert log["cause"]["rate_in"] == 352800
    v = diag.verdict(_dsd(out=176400), log)
    assert v["sentence"].startswith("HQPlayer describes sinc-medium as Any up: 176.4 kHz is under the 352.8 kHz "
                                    "HQPlayer converted this DSD64 track to")
    # the refusal with no rate named before it: HQPlayer's line speaks alone
    bare = {"cause": diag.classify([_DSD_ADD, _DSD_REFUSED[6]], "file:///E:/Music/D/01.dsf")}
    assert bare["cause"]["rate_in"] is None
    v = diag.verdict(_dsd(), bare)
    assert (v["cause"], v["sentence"]) == ("line", "HQPlayer stopped on it: “clHQPlayerEngine::Execute(): lInRate > "
                                                   "lOutRate”.")


def test_a_pcm_track_an_up_filter_stopped_under_its_rate_closes_at_the_first_stop():
    facts = _trace("rate_refused_filter")
    rate = facts["rate"]
    down = {**rate, "source": 88200, "inputs": {**rate["inputs"], "rate": 44100, "measured": "6.2.4",
                                                "filter": {"name": "sinc-medium", "ratio": "Any", "up": True}}}
    assert diag.names_cause(down)
    v = diag.verdict({**facts, "rate": down})
    assert (v["code"], v["cause"]) == ("rate_refused", "filter")
    assert v["sentence"] == ("HQPlayer describes sinc-medium as Any up: 44.1 kHz is under 88.2 kHz, and HQPlayer "
                             "stopped on this track.")
    # sinc-M: never stopped there, nothing named
    m = {**down, "inputs": {**down["inputs"], "filter": {"name": "sinc-M", "ratio": "2^x", "up": True}}}
    assert not diag.names_cause(m) and diag.verdict({**facts, "rate": m})["code"] == "not_played"
    # an "up" filter not tried may stop — sinc-Mx among them, compared with sinc-M only into 705.6 and 768 kHz:
    # its attempt waits for the window, and the stop, once seen, is said
    for name, ratio in (("sinc-short", "Any"), ("sinc-Mx", "2^x")):
        may = {**down, "inputs": {**down["inputs"], "filter": {"name": name, "ratio": ratio, "up": True}}}
        assert not diag.names_cause(may), name
        v = diag.verdict({**facts, "rate": may})
        assert (v["code"], v["cause"]) == ("rate_refused", "filter"), name
        assert v["sentence"] == (f"HQPlayer describes {name} as {ratio} up: 44.1 kHz is under 88.2 kHz, and "
                                 "HQPlayer stopped on this track.")


def test_an_advance_closed_on_the_refusal_of_a_filter_hqplayer_built_is_judged_by_it():
    # HQPlayer's own advance onto an 88.2 kHz entry, sinc-medium at 44.1 kHz: it builds the filter, shows one
    # playing status at 0 s, and logs its refusal — the attempt closed on that line can meet that status last
    case = _case("rate_refused_advance")
    facts = case["facts"]
    rate = facts["rate"]
    playing = {**facts["ticks"][-1], "state": "playing", "position": 0.0}
    built = {**facts, "end": "refused", "ticks": facts["ticks"] + [playing],
             "rate": {**rate, "source": 88200,
                      "inputs": {**rate["inputs"], "mode": "pcm", "rate": 44100, "measured": "6.2.4",
                                 "filter": {"name": "sinc-medium", "ratio": "Any", "up": True}}}}
    line = "! 2001/05/06 10:00:09 clHQPlayerEngine::Execute(): lInRate > lOutRate"
    v = diag.verdict(built, {"cause": diag.classify([line])})
    assert (v["code"], v["cause"]) == ("rate_refused", "filter"), v
    assert v["sentence"].endswith("HQPlayer's log: “clHQPlayerEngine::Execute(): lInRate > lOutRate”.")
    # the same status last with no refusal heard: nothing it says explains a stop
    assert diag.verdict({**built, "end": "window"})["code"] != "rate_refused"
    # nor for a Play: its close at the first stopped tick is the one that says "refused"
    play = {k: v for k, v in built.items() if k != "advance"}
    assert diag.verdict(play)["code"] != "rate_refused"


def test_an_advance_keeps_the_refusal_it_heard_when_its_log_is_read_after(fresh):
    # a DSD64 entry HQPlayer moved onto by itself, its refusal heard since the stop with the rate taken in;
    # the tail read after the close finds, from the file's add on, another play's cause first
    case = _case("rate_refused_advance")
    facts = case["facts"]
    rate = facts["rate"]
    line = "! 2001/05/06 10:00:09 clHQPlayerEngine::Execute(): lInRate > lOutRate"
    playing = {**facts["ticks"][-1], "state": "playing", "position": 0.0}
    a = diag.advance(1, facts["advance"]["serial"], 1.0, facts["t0"], facts["t0"])
    # the facts read before the follower heard it: the close puts what it heard in the trace
    dsd = {**facts, "end": "refused", "advance": a.snapshot()["advance"], "ticks": facts["ticks"] + [playing],
           "rate": {**rate, "source": 2822400, "dsd": True,
                    "inputs": {**rate["inputs"], "mode": "pcm", "rate": 88200, "measured": "6.2.4",
                               "filter": {"name": "sinc-medium", "ratio": "Any", "up": True}}}}
    a.heard(line, 176400)
    diag.close(a, dsd)
    assert (a.facts["advance"]["line"], a.facts["advance"]["rate_in"]) == (line, 176400)
    assert (a.verdict["code"], a.verdict["cause"]) == ("rate_refused", "filter"), a.verdict
    assert "under the 176.4 kHz HQPlayer converted this DSD64 track to" in a.verdict["sentence"]
    seek = "E 2001/05/06 10:00:02 FLAC__STREAM_DECODER_SEEK_ERROR"
    tail = {"lines": [_DSD_ADD, seek], "cause": diag.classify([_DSD_ADD, seek], "file:///E:/Music/D/01.dsf")}
    assert tail["cause"]["code"] == "decode_failed"
    diag.attach_log(a, tail)
    # the sheet shows the cause the verdict speaks of, the tail's lines beside it
    assert a.hqp_log["lines"] == tail["lines"] and a.hqp_log["cause"]["line"] == line
    assert a.verdict["code"] == "rate_refused"
    assert "under the 176.4 kHz HQPlayer converted this DSD64 track to" in a.verdict["sentence"]


# -- HQPlayer's own advance -----------------------------------------------------------

def _wait(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


def _stopped_status(serial=5):
    return SimpleNamespace(track_index=0, position=0.0, length=0.0, process_speed=0.0, input_fill=0.0,
                           output_fill=0.0, tracks_total=0, active_mode="PCM", active_filter="demo-sinc-a",
                           active_shaper="TPDF", active_rate=768000, src_rate=None, src_sdm=None,
                           track_serial=serial)


def test_the_start_signal_counts_an_advances_own_take_only():
    def tick(state, position, serial):
        return {"state": state, "position": position, "serial": serial}
    assert not diag.started([tick("stopped", 0.0, 5)])
    assert diag.started([tick("playing", 1.0, 5)], 5) and diag.started([tick("playing", 1.0, None)])
    assert diag.started([tick("playing", 0.2, 5), tick("playing", 0.6, 5)], 5)
    # a Play of that entry afterwards takes it again, one more: not this advance's start
    assert not diag.started([tick("stopped", 0.0, 5), tick("playing", 2.0, 6)], 5)


def test_a_status_of_the_track_a_jump_left_is_no_start_of_the_new_one():
    """HQPlayer answers a jump from the track it plays, and its status names
    that one, on the take before, for a read or two more: the start is under
    way till a status names a take of its own."""
    def playing(serial, track, position):
        return SimpleNamespace(**{**vars(_stopped_status(serial)), "track_index": track, "position": position})
    att = diag.Attempt(intent="select", slot=2)
    att.tick(playing(4, 1, 120.0), "playing", 9.0)
    att.record(CommandOutcome(10.0, "h", 1, "SelectTrack", {"index": "2"}, "OK", sent=9.9, at=10.0))
    att.tick(playing(4, 1, 121.0), "playing", 10.2)
    att.tick(playing(4, 1, 121.5), "playing", 10.7)
    assert att.under_way() and not att.moved()
    att.tick(playing(5, 2, 1.5), "playing", 12.2)
    assert att.moved() and not att.under_way()
    # HQPlayer plays on what it played, sounding, and never took the jump: over at the window, as before
    never = diag.Attempt(intent="select", slot=2, started=8.0)
    never.tick(playing(4, 1, 120.0), "playing", 9.0)
    never.record(CommandOutcome(10.0, "h", 1, "SelectTrack", {"index": "2"}, "OK", sent=9.9, at=10.0))
    never.tick(playing(4, 1, 131.0), "playing", 20.1, _seen((8.0, 8.5, 20.1)))
    assert never.due(20.1) == "window"
    # ...or stopped after it, and builds the jump first (CUDA): on its way past the window
    built = diag.Attempt(intent="select", slot=2)
    built.tick(playing(4, 1, 120.0), "playing", 9.0)
    built.record(CommandOutcome(10.0, "h", 1, "SelectTrack", {"index": "2"}, "OK", sent=9.9, at=10.0))
    built.tick(playing(4, 1, 121.0), "playing", 10.2)
    built.tick(_stopped_status(4), "stopped", 21.0)
    assert built.due(21.0) is None and built.under_way()
    # a tap on the very row that plays, its take not moved: started where its position moves
    again = diag.Attempt(intent="select", slot=1)
    again.tick(playing(4, 1, 120.0), "playing", 9.0)
    again.record(CommandOutcome(10.0, "h", 1, "SelectTrack", {"index": "1"}, "OK", sent=9.9, at=10.0))
    again.tick(playing(4, 1, 1.5), "playing", 11.7)
    assert again.moved()
    # a Play that resumes a paused track moves no take: its status is the start's
    resumed = diag.Attempt(intent="play", slot=1)
    resumed.tick(playing(4, 1, 120.0), "paused", 9.0)
    resumed.record(CommandOutcome(10.0, "h", 1, "Play", {}, "OK", sent=9.9, at=10.0))
    resumed.tick(playing(4, 1, 121.0), "playing", 10.7)
    assert resumed.moved()


def test_a_start_whose_command_got_no_answer_is_over_at_hqplayers_first_answer_after():
    """Stopped, or playing on what it played, the take not moved: no answer
    is to come. Not on a status from before that command, nor where HQPlayer
    took the start or played it."""
    def outcome(ts, command, result):
        return CommandOutcome(ts, "h", 1, command, {"index": "2"} if command == "SelectTrack" else {}, result,
                              "" if result == "OK" else "no answer", sent=ts - 0.1, at=ts)

    def playing(serial, track, position):
        return SimpleNamespace(**{**vars(_stopped_status(serial)), "track_index": track, "position": position})

    def attempt(serial, state="playing"):
        att = diag.Attempt(intent="select", slot=2)
        att.tick(playing(serial, 1, 120.0) if state == "playing" else _stopped_status(serial), state, 9.0)
        return att
    lost = attempt(4)
    lost.record(outcome(10.0, "SelectTrack", "lost"))
    assert lost.due(10.1) is None
    lost.tick(playing(4, 1, 121.0), "playing", 10.2)
    assert lost.due(10.2) == "window"
    # its SelectTrack answered, a status, then the Play that got no answer
    late = attempt(4, "stopped")
    late.record(outcome(10.0, "SelectTrack", "OK"))
    late.tick(_stopped_status(4), "stopped", 10.2)
    late.record(outcome(12.0, "Play", "lost"))
    assert late.due(12.1) is None
    late.tick(_stopped_status(4), "stopped", 12.2)
    assert late.due(12.2) == "window"
    # it took the start: between the two tracks, the next still built
    took = attempt(4)
    took.record(outcome(10.0, "SelectTrack", "lost"))
    took.tick(_stopped_status(5), "stopped", 10.2)
    assert took.due(10.3) is None and took.under_way()
    # HQPlayer 5, which names no take: it played, and stopped within the window
    five = attempt(None, "stopped")
    five.record(outcome(10.0, "Play", "lost"))
    five.tick(playing(None, 2, 0.0), "playing", 10.2)
    five.tick(_stopped_status(None), "stopped", 11.2)
    assert five.due(11.3) is None


def test_a_start_hqplayer_has_yet_to_take_is_watched_past_the_window_and_one_it_stopped_is_under_way_no_more():
    def playing(serial):
        return SimpleNamespace(**{**vars(_stopped_status(serial)), "track_index": 1})
    # its track_serial before the command, from a status read before it, then a Play answered at 10.0
    att = diag.Attempt(intent="play", serial_before=3)
    att.tick(_stopped_status(4), "stopped", 9.0)
    att.record(SimpleNamespace(during=None, command="Play", ts=10.0, sent=9.99, at=10.0, failed=False,
                               result="OK", message="", attributes={}))
    assert att.serial_before == 4
    # building on CUDA first: stopped, the serial as it was — a start, not a stop, past the window
    att.tick(_stopped_status(4), "stopped", 10.5)
    att.tick(_stopped_status(4), "stopped", 19.0)
    assert att.under_way() and not att.stopped_at_start()
    assert att.due(10.0 + diag.OBSERVE_S + 1.0) is None
    # the engine runs: the serial one more, HQPlayer plays at 0 s
    att.tick(playing(5), "playing", 20.0)
    assert att.under_way()
    # then it stops what it took: no start under way, judged at once past the window
    att.tick(_stopped_status(5), "stopped", 21.0)
    assert not att.under_way() and att.due(21.0) == "window"
    # a start it takes and refuses at once moves the serial: that stop is the refusal look
    refused = diag.Attempt(intent="play", serial_before=4)
    refused.record(SimpleNamespace(during=None, command="Play", ts=10.0, sent=9.99, at=10.0, failed=False,
                                   result="OK", message="", attributes={}))
    refused.tick(_stopped_status(5), "stopped", 10.5)
    assert not refused.under_way() and refused.stopped_at_start()
    # HQPlayer 5 names no serial: a stop at its start waits for the window, as ever
    old = diag.Attempt(intent="play")
    old.record(SimpleNamespace(during=None, command="Play", ts=10.0, sent=9.99, at=10.0, failed=False,
                               result="OK", message="", attributes={}))
    old.tick(_stopped_status(None), "stopped", 10.5)
    assert old.under_way() and old.due(10.0 + diag.OBSERVE_S + 1.0) == "window"


def test_an_advance_is_watched_from_its_first_stop_to_its_deadline():
    att = diag.advance(1, 5, 1.04, 1000.0, 1000.0)
    assert (att.intent, att.slot, att.t0) == ("advance", 2, 1000.0)
    assert att.advance["deadline"] == pytest.approx(1000.0 + 2 * 1.04 + 11.0)
    att.tick(_stopped_status(), "stopped", 1000.0)          # the first stopped tick, asked for at t0
    assert [t["ts"] for t in att.snapshot()["ticks"]] == [1000.0]
    # a stop the rule may explain, at its first tick: the close there is a Play's, not an advance's
    assert not att.stopped_at_start()
    assert att.due(1013.0) is None and att.due(1013.1) == "window"
    assumed = diag.advance(1, 5, None, 1000.0, 1000.0)
    assert (assumed.advance["output_delay"], assumed.advance["delay_assumed"]) == (3.5, True)
    assert assumed.advance["deadline"] == pytest.approx(1000.0 + 2 * 3.5 + 11.0)


# -- the start on the meter stream ------------------------------------------------------

def _tick(ts, state="playing", track=1, position=0.0, serial=None):
    return {"ts": ts, "state": state, "track": track, "position": position, "serial": serial}


def _seen(*runs, opened=None, slow=0.0):
    """What the meter showed: runs as (since, start, last), one session from `opened`; their wall clock the
    same — or, `slow`, the monotonic clock behind it by that share of the time since the first run's start
    (a VM's rate error, B-285 O1): `start_at`/`last_at` then run that much ahead of `start`/`last`."""
    first = min((r[1] for r in runs), default=None)

    def wall(t):
        return t + (t - first) * slow / (1.0 - slow)
    return {"sessions": [{"open": opened if opened is not None else min(r[0] for r in runs), "first": first,
                          "closed": None}],
            "runs": [{"since": a, "start": b, "last": c, "frames": int((c - b) / 0.16) + 1,
                      "start_at": wall(b), "last_at": wall(c)} for a, b, c in runs]}


def test_frames_running_while_a_status_names_the_entry_it_plays_are_its_start():
    # its Status names the entry and keeps the position at 0 for seconds while the meter shows sound
    lagging = [_tick(10.1, track=0), _tick(11.0), _tick(12.0)]
    assert not diag.started(lagging)
    assert diag.started(lagging, meter=_seen((5.0, 10.6, 14.0)))
    # the frames came seconds after the status, or ended seconds before it: nothing beside it
    assert not diag.started([_tick(11.0)], meter=_seen((5.0, 13.0, 14.0)))
    assert not diag.started([_tick(11.0)], meter=_seen((5.0, 6.0, 9.9)))
    # an opening status names no entry yet
    assert not diag.started([_tick(11.0, track=0)], meter=_seen((5.0, 10.6, 14.0)))


def test_sound_after_the_take_and_a_quiet_the_meter_watched_is_its_start_though_no_status_names_it():
    stale = [_tick(10.1, track=0), _tick(11.0, track=0)]
    # the meter watched, quiet, through the take (a Play from stopped): the sound is the take's
    assert diag.started(stale, meter=_seen((9.0, 10.6, 20.0)), take=10.0)
    # ... but sound that began before the take is not
    assert not diag.started(stale, meter=_seen((5.0, 9.0, 20.0)), take=10.0)
    # a session opened after the take whose sound came at once may have caught what played before it
    assert not diag.started(stale, meter=_seen((10.3, 10.4, 20.0)), take=10.0)
    # ... one quiet for a while first did not
    assert diag.started(stale, meter=_seen((10.3, 11.0, 20.0)), take=10.0)
    # HQPlayer's own advance onto a refused entry, live: the window opened at its first stopped tick, and the entry
    # before sounded on for 80 ms (2026-10-22); a jump's window opened a moment before its SelectTrack went
    assert not diag.started(stale, meter=_seen((10.0, 10.02, 10.08)), take=10.0)
    assert not diag.started(stale, meter=_seen((9.995, 10.1, 10.4)), take=10.0)


def test_the_sound_a_jump_leaves_is_no_start_beside_a_status_that_names_the_next():
    # HQPlayer names the entry tapped, at 0, while the one it left sounds on for a moment past the take
    named = [_tick(10.15, track=2)]
    assert not diag.started(named, meter=_seen((5.0, 6.0, 10.4)), take=10.0)
    # the sound goes on past the status: the next entry's
    assert diag.started(named, meter=_seen((5.0, 6.0, 12.0)), take=10.0)


def test_a_burst_a_stalled_stream_delivers_at_once_is_no_resume():
    """The sound from before the take, held up past a quiet of the stream's own and delivered in one read."""
    stale = [_tick(10.1, track=0), _tick(11.0, track=0)]
    assert not diag.started(stale, meter=_seen((9.4, 10.5, 10.5)), take=10.0)
    assert diag.started(stale, meter=_seen((9.4, 10.5, 11.2)), take=10.0)


def test_a_position_a_seek_set_is_no_start_and_a_move_from_it_is():
    # a resume at 60 s: Status at the second its start's Seek (answered at 10.0) set, standing there while it builds
    ticks = [_tick(9.5, "stopped", 1, 0.0), _tick(10.5, position=60.0), _tick(11.5, position=60.0)]
    assert not diag.started(ticks, seeks=[(10.0, 60.0)])
    assert diag.started(ticks + [_tick(12.5, position=60.4)], seeks=[(10.0, 60.0)])     # it moves from there
    assert diag.started(ticks[:2] + [_tick(11.5, position=61.0)], seeks=[(10.0, 60.0)])
    assert diag.started(ticks)                          # with no Seek, 60 s is a move from 0
    # a move before a Seek made since stands; a Seek made since sets where the move is read from
    moving = [_tick(5.0, position=0.0), _tick(6.0, position=1.0), _tick(10.5, position=120.0)]
    assert diag.started(moving, seeks=[(10.0, 120.0)])
    assert not diag.started([_tick(5.0, position=0.4), _tick(10.5, position=120.0), _tick(11.5, position=120.0)],
                            seeks=[(10.0, 120.0)])


def test_sound_after_a_status_of_another_take_is_no_start_of_the_advance():
    ticks = [_tick(100.0, "stopped", 0, serial=6), _tick(101.0, "playing", 0, serial=7)]    # a Play since, its own take
    assert not diag.started(ticks, 6, _seen((40.0, 101.5, 105.0)), take=100.0)
    assert diag.started(ticks[:1], 6, _seen((40.0, 101.5, 105.0)), take=100.0)


def test_the_tail_after_hqplayers_own_advance_is_no_start_and_what_follows_its_gap_is():
    # its own Next at 100.0 (the first stopped tick, track_serial 6): stopped on no entry while the entry before
    # plays out the tail of its output delay
    tail = [_tick(100.0, "stopped", 0, serial=6), _tick(101.0, "stopped", 0, serial=6),
            _tick(102.0, "stopped", 0, serial=6)]
    flowing = _seen((40.0, 40.2, 103.0))
    assert not diag.started(tail, 6, flowing, take=100.0)
    opened_at_the_stop = _seen((100.1, 100.2, 103.0))           # the window opened with the advance
    assert not diag.started(tail, 6, opened_at_the_stop, take=100.0)
    # the tail ends, the next entry builds, and its frames begin after a gap: its start
    after = {**flowing, "runs": flowing["runs"] + _seen((103.0, 104.4, 106.0))["runs"]}
    assert diag.started(tail, 6, after, take=100.0)
    # a status of another take beside those frames is no start of this advance
    assert not diag.started([_tick(104.5, serial=7)], 6, flowing, take=100.0)


def test_an_attempt_takes_its_entry_when_its_first_transport_command_went():
    att = diag.Attempt(intent="play", slot=1, started=999.5)
    att.record(CommandOutcome(1000.0, "h", 1, "Play", {}, "OK", sent=999.6, at=1_800_000_000.0))
    assert (att.t0, att.take) == (1000.0, 999.6)
    # its wall clock is the same moment, the send's — the answer's less its round trip
    assert att.take_at == pytest.approx(1_799_999_999.6, abs=1e-3)
    att.tick(_stopped_status(), "stopped", 1000.1, _seen((998.0, 1000.05, 1001.0)))
    assert att.moved()                          # its frames began after the Play went, before its answer
    assert diag.advance(1, 5, 1.0, 2000.0, 2000.0).take == 2000.0


def test_an_attempt_keeps_what_the_meter_showed_from_its_beginning_on():
    att = diag.Attempt(intent="play", slot=1, started=1000.0)
    shown = {"sessions": [{"open": 900.0, "first": 901.0, "closed": 950.0},
                          {"open": 999.0, "first": None, "closed": None}],
             "runs": [{"since": 900.0, "start": 901.0, "last": 949.0, "frames": 300}]}
    att.tick(_stopped_status(), "stopped", 1000.5, shown)
    assert att.snapshot()["meter"] == {"sessions": [{"open": 999.0, "first": None, "closed": None}], "runs": []}


def test_a_status_asked_before_the_attempts_own_stop_says_nothing_of_what_its_start_goes_to():
    """A new queue's Stop, then its Play: a status asked before that Stop —
    HQPlayer playing what it played — keeps its serial as the one from
    before, but the start goes to a stopped HQPlayer (review round 2 of
    HQP-POLLER-1: a tick's hand-over had it playing again)."""
    att = diag.Attempt(intent="replace", slot=1)
    att.record(CommandOutcome(1000.0, "h", 1, "Stop", {}, "OK", sent=999.8, at=1000.0))
    att.asked_before(_stopped_status(serial=7), "playing", 999.7)
    assert (att.from_entry, att.serial_before) == (False, 7)
    att.asked_before(_stopped_status(serial=7), "playing", 999.9)     # asked after the Stop went
    assert att.from_entry


@pytest.mark.parametrize("before, going", [("playing", True), ("paused", True), ("stopped", False)])
def test_a_stop_with_its_take_moved_is_a_refusal_only_where_hqplayer_stood_on_no_entry(before, going):
    """Sent to an HQPlayer that plays or is paused, a start stops it on no
    entry, its take one more, while it changes the rate; sent to a stopped
    one, that stop is its refusal. Till 2026-12-26 it was one from a pause."""
    att = diag.Attempt(intent="next")
    att.asked_before(_stopped_status(serial=7), before, 999.9)
    att.record(CommandOutcome(1000.0, "h", 1, "Next", {}, "OK", sent=1000.0, at=1000.0))
    att.tick(_stopped_status(8), "stopped", 1000.5)
    assert att.under_way() is going


def test_a_status_asked_for_before_the_transport_command_is_no_tick_of_the_attempt():
    att = diag.Attempt(intent="play", slot=1)
    att.record(CommandOutcome(1000.0, "h", 1, "Play", {}, "OK", at=1000.0))
    # asked for before the Play went: what HQPlayer held then, stopped at 0 after a replace's Stop
    att.tick(_stopped_status(), "stopped", 999.9)
    assert att.snapshot()["ticks"] == [] and not att.stopped_at_start()
    # taken and stopped at once (Desktop 6.2.4 counts a refused Play's take too): the refusal look
    att.tick(_stopped_status(6), "stopped", 1000.2)
    assert [t["ts"] for t in att.snapshot()["ticks"]] == [1000.2] and att.stopped_at_start()


def test_hqplayers_log_is_followed_from_the_stop_a_whole_line_at_a_time(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "hqplayer_data_dir", str(tmp_path))
    log = tmp_path / "HQPlayer9Desktop.log"
    # a refusal from before the stop is no refusal of this advance
    log.write_text("E 2001/05/06 09:00:00 Requested filter not possible with this rate combination "
                   "48000/705600, stop\n", encoding="utf-8")
    woke = threading.Event()
    att = diag.advance(1, 5, 1.0, time.monotonic(), time.time())
    att.follow({"version": "9"}, woke.set)
    assert _wait(lambda: att.snapshot()["advance"]["log"] == "followed")
    line = "E 2001/05/06 10:00:09 Requested filter not possible with this rate combination 48000/705600, stop"
    with open(log, "a", encoding="utf-8") as f:
        f.write(line[:40])
    att.follower.wake()
    assert _wait(lambda: att.follower.offset == log.stat().st_size)      # half a line, read: it waits
    assert att.end is None and not woke.is_set()
    with open(log, "a", encoding="utf-8") as f:
        f.write(line[40:] + "\n")
    att.follower.wake()
    assert _wait(woke.is_set)
    assert att.end == "refused" and att.snapshot()["advance"]["line"] == line


def test_a_filter_hqplayer_built_and_then_refused_closes_an_advance_too(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "hqplayer_data_dir", str(tmp_path))
    log = tmp_path / "HQPlayer9Desktop.log"
    log.write_text("", encoding="utf-8")
    woke = threading.Event()
    att = diag.advance(1, 5, 1.0, time.monotonic(), time.time())
    att.follow({"version": "9"}, woke.set)
    assert _wait(lambda: att.snapshot()["advance"]["log"] == "followed")
    with open(log, "a", encoding="utf-8") as f:
        f.write("\n".join(_DSD_REFUSED[2:]) + "\n")
    att.follower.wake()
    assert _wait(woke.is_set)
    # with the rate its engine took in, read since the stop: that play's own
    assert att.end == "refused" and att.snapshot()["advance"]["line"] == _DSD_REFUSED[6]
    assert att.snapshot()["advance"]["rate_in"] == 176400


def test_a_log_gone_or_cut_leaves_an_advance_to_its_deadline_with_one_line(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(settings, "hqplayer_data_dir", str(tmp_path))
    gone = diag.advance(1, 5, 1.0, time.monotonic(), time.time())
    gone.follow({"version": "9"}, lambda: None)
    assert _wait(lambda: f"not followed for attempt {gone.id}" in caplog.text and not gone.follower.alive())
    assert gone.snapshot()["advance"]["log"] is None and gone.end is None
    log = tmp_path / "HQPlayer9Desktop.log"
    log.write_text("I 2001/05/06 10:00:00 Play (1/0)\n" * 50, encoding="utf-8")
    cut = diag.advance(1, 5, 1.0, time.monotonic(), time.time())
    cut.follow({"version": "9"}, lambda: None)
    assert _wait(lambda: cut.snapshot()["advance"]["log"] == "followed")
    log.write_text("I 2001/05/06 10:00:09 rotated\n", encoding="utf-8")     # cut, or another file there
    for _ in range(3):
        cut.follower.wake()
    # its line is the follower's last word, said after the state
    assert _wait(lambda: cut.snapshot()["advance"]["log"] == "lost" and not cut.follower.alive())
    assert cut.end is None and caplog.text.count(f"attempt {cut.id}") == 1


def test_while_a_log_read_hangs_a_newer_advance_starts_none(monkeypatch):
    release = threading.Event()

    def hanging(info):                  # an open on a mount that dropped
        release.wait(5.0)
        return None, "gone", None
    monkeypatch.setattr(diag, "_local_log", hanging)
    first = diag.advance(1, 5, 1.0, time.monotonic(), time.time())
    first.follow({"version": "9"}, lambda: None)
    second = diag.advance(2, 6, 1.0, time.monotonic(), time.time())
    second.follow({"version": "9"}, lambda: None)
    # its deadline alone, and the trace says why
    assert second.follower is None and second.snapshot()["advance"]["log"] == "hung"
    release.set()
    assert _wait(lambda: not first.follower.alive())
    third = diag.advance(3, 7, 1.0, time.monotonic(), time.time())
    third.follow({"version": "9"}, lambda: None)
    assert third.follower is not None and _wait(lambda: not third.follower.alive())


def test_the_verdict_quotes_hqplayer_and_names_the_next_step():
    v = diag.verdict(_trace("rejected_add_error"))
    assert v["quote"] == "Unable to open file" and "Unable to open file" in v["sentence"]
    assert "file exists" in v["next"]                   # a path on this machine
    assert "Rescan" in diag.verdict(_trace("rejected_held_copy_moved"))["next"]
    assert "Empty transport" in diag.verdict(_trace("rejected_empty_transport"))["quote"]


def test_no_fetch_names_the_address_and_the_port_to_open():
    v = diag.verdict(_trace("no_fetch_stream"))
    assert "192.168.1.88:8830" in v["sentence"]
    assert "TCP 8830" in v["next"]


def test_proxy_statuses_name_their_cause():
    assert diag.verdict(_trace("proxy_404"))["status"] == 404
    assert "restarts" in diag.verdict(_trace("proxy_404"))["sentence"]
    assert "missing" in diag.verdict(_trace("proxy_500"))["sentence"]
    assert "bug" in diag.verdict(_trace("proxy_403"))["sentence"]


def test_too_slow_names_the_dsp_setting():
    v = diag.verdict(_trace("too_slow_speed"))
    assert v["speed"] == 0.82
    assert "poly-sinc-gauss-xla" in v["sentence"] and "DSD512" in v["sentence"]
    assert diag.verdict(_trace("too_slow_output_draining"))["output_fill"] == 0.05


def test_a_command_that_never_left_is_unreachable_with_the_trial_hint():
    v = diag.verdict(_trace("unreachable_trial_stop"))
    assert "30 minutes" in v["next"] and "192.168.1.53:4321" in v["sentence"]


# -- the run behind the notice ---------------------------------------------------------

def _close(code_trace, **over):
    a = diag.Attempt(intent="select", slot=3)
    facts = {**_trace(code_trace), **over}
    return a, diag.close(a, facts)


def test_three_failures_in_a_row_are_a_failing_run(fresh):
    assert _close("no_fetch_stream")[1] is False
    assert _close("no_fetch_stream")[1] is False
    assert diag.failing_run() is None
    _, changed = _close("no_fetch_stream")
    run = diag.failing_run()
    assert changed and run["code"] == "no_fetch" and run["count"] == 3
    _, changed = _close("interrupted_superseded")      # not counted, not a break
    assert not changed and diag.failing_run()["count"] == 3
    _, changed = _close("played_stream")
    assert changed and diag.failing_run() is None


def test_a_different_failure_breaks_the_run(fresh):
    for _ in range(3):
        _close("proxy_404")
    _close("not_played_stream")
    assert diag.failing_run() is None


def test_a_failure_the_slot_has_played_through_is_cleared(fresh):
    # Three plays judged failed on slot 3 of queue 7 — a failing run ...
    attempts = [_close("not_played_stream", slot=3, generation=7)[0] for _ in range(3)]
    assert diag.failing_run()["count"] == 3
    # ... another slot, another queue playing: they still explain it
    assert diag.note_playing(2, 7) is False
    assert diag.note_playing(3, 8) is False
    assert diag.failing_run()["count"] == 3
    # that very slot playing: the newest failure explains nothing now, the run ends
    assert diag.note_playing(3, 7) is True
    assert attempts[-1].cleared and diag.failing_run() is None
    assert diag.note_playing(3, 7) is False
    # a played attempt has nothing to clear
    played, _ = _close("played_stream", slot=3, generation=7)
    assert diag.note_playing(3, 7) is False and not played.cleared


def test_a_failure_behind_a_later_unreachable_attempt_is_still_cleared(fresh):
    # Play pressed again while HQPlayer was still silent: the gate's GetInfo
    # timed out, an unreachable attempt is the newest — the failure on slot 3
    # must still clear once HQPlayer plays it, not come back at the album's end
    failed, _ = _close("not_played_stream", slot=3, generation=7)
    diag.record_unreachable("GetInfo: timed out", {})
    diag.note_playing(3, 7)
    assert failed.cleared


def _ticked(a, ts, state, position):
    a.ticks.append({"ts": ts, "state": state, "track": 3, "position": position, "length": 300.0,
                    "speed": 2.0, "in_fill": -1.0, "out_fill": 0.9, "tracks_total": 4,
                    "mode": "SDM (DSD)", "filter": "sinc-MGa", "shaper": "ASDM7ECv3",
                    "rate": 11289600})


def test_a_start_still_initialising_is_watched_until_the_position_moves():
    # Play, then HQPlayer says it plays while a long filter initialises —
    # the position at 0, its control port silent for a while — and the
    # audio leaves seven seconds after Play (HQPlayer's log, 2026-10-03)
    a = diag.Attempt(intent="play", slot=3)
    a.t0 = 1000.0
    for ts in (1001.0, 1002.0, 1003.0):
        _ticked(a, ts, "playing", 0.0)
    a.misses.append({"ts": 1008.0, "message": "Status: no answer within 4 s", "silent": True})
    assert a.due(1010.5) is None                       # past the window: still starting
    _ticked(a, 1011.0, "playing", 0.4)
    assert a.due(1011.5) == "window"                   # it moved: judged now, as played


def test_a_state_hqplayer_does_not_name_is_watched_like_a_start():
    # Embedded 6.2.3 said state 5 while it started a play (2026-10-03)
    a = diag.Attempt(intent="play", slot=3)
    a.t0 = 1000.0
    for ts in (1001.0, 1004.0, 1008.0):
        _ticked(a, ts, "unknown", 0.0)
    assert a.due(1010.5) is None                       # past the window: still starting
    _ticked(a, 1011.0, "playing", 1.5)
    assert a.due(1011.5) == "window"


def test_an_hqplayer_gone_mid_start_is_judged_at_the_window():
    # it refused the reads (a trial stop, a power cut): away, not building
    a = diag.Attempt(intent="play", slot=3)
    a.t0 = 1000.0
    _ticked(a, 1001.0, "playing", 0.0)
    a.misses.append({"ts": 1004.0, "message": "connect to hqp:4321: refused", "silent": False})
    assert a.due(1000.0 + diag.OBSERVE_S + 0.5) == "window"


def test_a_start_that_never_moves_is_judged_at_the_limit():
    a = diag.Attempt(intent="play", slot=3)
    a.t0 = 1000.0
    for i in range(1, 70):
        _ticked(a, 1000.0 + i, "playing", 0.0)
    assert a.due(1000.0 + diag.START_LIMIT_S - 1) is None
    assert a.due(1000.0 + diag.START_LIMIT_S) == "window"


def test_a_stopped_hqplayer_is_judged_at_the_window():
    a = diag.Attempt(intent="play", slot=3)
    a.t0 = 1000.0
    for ts in range(1001, 1010):
        _ticked(a, float(ts), "stopped", 0.0)
    assert a.due(1000.0 + diag.OBSERVE_S) == "window"


def test_only_a_silent_status_socket_is_watched_like_a_start():
    # the WSL2 hop flapping while the music plays on: no tick at all yet
    a = diag.Attempt(intent="select", slot=3)
    a.t0 = 1000.0
    a.misses.append({"ts": 1004.0, "message": "Status: no answer within 4 s", "silent": True})
    assert a.due(1010.5) is None
    _ticked(a, 1012.0, "playing", 12.0)
    assert a.due(1012.5) == "window"


def test_an_unreachable_run_ends_when_hqplayer_answers(fresh):
    for _ in range(3):
        diag.record_unreachable("GetInfo: timed out", {})
    assert diag.failing_run()["code"] == "unreachable"
    assert diag.note_answered() is True
    assert diag.failing_run() is None
    assert diag.note_answered() is False


# -- rings and attempts --------------------------------------------------------------------

def test_the_client_error_ring_keeps_the_last_50_newest_first():
    HQPlayerClient._error_ring.clear()
    client = HQPlayerClient("192.168.1.53", 4321)
    for i in range(60):
        client._outcome("PlaylistAdd", {"uri": f"file:///E:/Music/Artist/Album/{i:02d}.flac"},
                        "Error", f"refused {i}")
    errors = HQPlayerClient.last_errors()
    assert len(errors) == 50
    assert errors[0]["message"] == "refused 59" and errors[-1]["message"] == "refused 10"
    assert errors[0]["attributes"]["uri"] == "file://…/Album/59.flac"
    assert client.last_error.message == "refused 59"
    client._outcome("Play", {}, "OK")
    assert len(HQPlayerClient.last_errors()) == 50       # an accepted command is no error
    HQPlayerClient._error_ring.clear()


def test_a_status_is_dated_by_the_wall_clock_when_it_was_asked_for(monkeypatch):
    """TrackStatus.at is the moment `sent_at` names — the request going onto
    the connection, as the tick's read_at — never its answer's: a span between
    two of them is the span between their asks (B-285 O1)."""
    import xml.etree.ElementTree as ET
    client = HQPlayerClient("192.168.1.53", 4321)
    monkeypatch.setattr(client, "_execute_command",
                        lambda *a, **k: ET.fromstring('<Status state="2" position="10"/>'))
    client.sent_at = time.monotonic() - 3.0
    status = client.get_status()
    assert status.at == pytest.approx(time.time() - 3.0, abs=0.5)


def test_the_attempt_ring_keeps_the_last_20(fresh):
    ids = [_close("played_stream")[0].id for _ in range(25)]
    kept = [a.id for a in diag.attempts()]
    assert len(kept) == 20 and kept == ids[:-21:-1]
    assert diag.find(ids[0]) is None and diag.find(ids[-1]) is not None
    assert len(set(ids)) == 25                            # ids never repeat


def test_a_final_refusal_settles_the_attempt_but_a_retried_one_does_not():
    a = diag.Attempt(intent="play")
    out = lambda result, msg="": CommandOutcome(1.0, "h", 1, "Play", {}, result, msg, at=1.0)  # noqa: E731
    a.record(out("Error", "not yet"))
    a.record(out("OK"))
    a.intent_done(None)
    assert a.end is None and a.t0 == 1.0                 # the second Play was accepted
    b = diag.Attempt(intent="play")
    b.record(out("Error", "Empty transport"))
    b.intent_done(None)
    assert b.end == "hard"


def test_a_select_moves_the_expected_slot():
    a = diag.Attempt(intent="replace", slot=1)
    a.record(CommandOutcome(1.0, "h", 1, "SelectTrack", {"index": "2"}, "OK", at=1.0))
    assert a.slot == 2


# -- redaction ------------------------------------------------------------------------------

def test_paths_leave_only_their_last_two_components():
    assert redact_path("E:/Music/Genre/Artist/Album/03. Track.flac") == \
        "…/Album/03. Track.flac"
    assert redact_path(r"E:\Music\A\B\c.flac") == "…/B/c.flac"
    assert redact_uri("file:///media/usb/Music/Album/x.flac") == "file://…/Album/x.flac"
    assert redact_uri("http://192.168.1.88:8830/file/AbCdEfGhIjKlMnOpQrSt") == \
        "http://192.168.1.88:8830/file/AbCdEf…"
    assert redact_uri("Album") == "Album"


def test_paths_inside_log_lines_are_cut_wherever_they_stand():
    quoted = ('# 2026/09/30 15:16:16 clPlaylist::AddURI("file:///E:/Music/Album/03. Track.flac"): '
              'clFileIO::Open(): CreateFile("E:\\Music\\Album\\03. Track.flac"): '
              'The system cannot find the path specified.')
    out = diag.redact_text(quoted)
    assert 'AddURI("file://…/Album/03. Track.flac")' in out
    assert 'CreateFile("…/Album/03. Track.flac")' in out
    assert out.endswith("The system cannot find the path specified.")
    eol = "& 2026/06/26 13:46:22 Playlist add file: E:/Music/Genre/Artist/Other Album/07. Song.flac"
    assert diag.redact_text(eol).endswith("Playlist add file: …/Other Album/07. Song.flac")
    token = "& 2026/09/27 12:48:17 Playlist add URI: http://192.168.1.88:8830/file/Fx3kQp9TzL0aWm2Rb7Yd"
    assert diag.redact_text(token).endswith("/file/Fx3kQp…")


def test_shares_and_any_absolute_path_are_cut_too():
    assert redact_uri("\\\\NAS\\Music\\Artist\\Album\\01.flac") == "…/Album/01.flac"
    unc = ('# 2026/09/30 15:16:16 clPlaylist::AddURI("file:////NAS/Music/Artist/Album/01.flac"): '
           'CreateFile("\\\\NAS\\Music\\Artist\\Album\\01.flac"): The system cannot find the path specified.')
    out = diag.redact_text(unc)
    assert "NAS" not in out and out.count("…/Album/01.flac") == 2
    assert diag.redact_text("& 2026/10/02 12:00:00 Playlist add file: /run/media/someone/Music/Album/01.flac") \
        .endswith("…/Album/01.flac")
    win = "  2026/10/01 21:38:27 Set transport (240): C:\\Users\\someone\\AppData\\Local\\HQPlayer\\current.m3u8"
    assert "someone" not in diag.redact_text(win)
    untouched = "& 2026/10/02 12:00:00 Play (-1/0)"
    assert diag.redact_text(untouched) == untouched
    # A folder names an artist and an album: only a file keeps its last parts
    assert diag.redact_text(r"& 2026/10/02 12:00:00 Library: scanning E:\Music\Some Artist\Some Album") \
        .endswith("Library: scanning [path]")
    assert diag.redact_text("& 2026/10/02 12:00:00 scanning /music/SomeArtist/SomeAlbum").endswith("scanning [path]")


def test_a_redacted_trace_names_no_full_path(fresh):
    a, _ = _close("rejected_not_kept_slots_shifted")
    diag.attach_log(a, {"lines": ["& 2026/06/26 13:46:22 Playlist add file: "
                                  "E:/Music/Genre/Artist/Album/03. Track.flac"],
                        "where": r"C:\Users\someone\AppData\Local\HQPlayer\HQPlayer6Desktop.log",
                        "note": None, "cause": None, "source": "local"})
    whole = json.dumps(diag.public(a, redact=False), ensure_ascii=False)
    assert "E:/Music/Genre" in whole
    # The media-proxy token is the capability that serves the file.
    streamed, _ = _close("played_stream")
    assert diag.public(streamed, redact=True)["facts"]["token"] == "AbCdEf…"
    cut = json.dumps(diag.public(a, redact=True), ensure_ascii=False)
    assert "E:/Music" not in cut and "Genre/" not in cut and "someone" not in cut
    assert "…/Album/03. Track.flac" in cut


def test_a_trace_leaves_naming_its_track_by_its_ids_format_and_length(fresh):
    """The `playback` scope a person sends names a trace's track as the node
    knows it — its ids, format and length — never by its title, artist or
    album, nor by its file's name; the node's own view keeps them."""
    from desktop.p2p.diag_protocol import scrub_detail
    named = {"title": "Some Song Title", "artist": "Some Artist", "album": "Some Album"}
    facts = _trace("no_fetch_stream")
    _close("no_fetch_stream",
           item={**facts["item"], **named, "format": "flac", "length": 241.0},
           handover={**facts["handover"], "title": named["title"], "artist": named["artist"],
                     "format": "flac", "length": 241.0},
           expected_uri="file:///music/Some Artist/Some Album/05 Some Song Title.flac")
    view = diag.bundle_view(diag.log_source(None, {}), {})
    assert "Some" not in json.dumps(scrub_detail(view), ensure_ascii=False)
    [sent] = view["attempts"]
    assert sent["facts"]["item"] == {"track_id": "t-3", "media_file_id": 33, "kind": "file",
                                     "format": "flac", "length": 241.0}
    assert {"format": "flac", "length": 241.0, "track_id": "t-3"}.items() <= sent["facts"]["handover"].items()
    assert not {"title", "artist"} & sent["facts"]["handover"].keys()
    assert diag.public(diag.attempts()[0], redact=False)["facts"]["item"]["title"] == "Some Song Title"


# -- HQPlayer's own log ---------------------------------------------------------------------

def _log_lines():
    rows = (FIXTURES / "hqp_log_lines.txt").read_text(encoding="utf-8").splitlines()
    return [tuple(r.split("\t", 1)) for r in rows if r]


@pytest.mark.parametrize("code,line", _log_lines(), ids=lambda x: x[:40])
def test_observed_lines_name_their_cause(code, line):
    cause = diag.classify([line])
    assert (cause["code"] if cause else "-") == code


def test_without_its_file_in_the_log_the_newest_cause_answers():
    lines = ["# 2026/10/02 12:00:00 snd_pcm_open(): Device or resource busy",
             "# 2026/10/02 12:05:00 NAA output network timeout"]
    assert diag.classify(lines, "file:///E:/Music/Artist/Album/01.flac")["code"] == "naa_lost"
    # A folder named "file" is part of a path, not a media-proxy token.
    assert diag._needles("file:///E:/Music/file/01.flac") == \
        ["E:/Music/file/01.flac", "E:\\Music\\file\\01.flac"]


def test_the_cause_is_read_from_the_attempts_own_add_onward():
    uri = "http://192.168.1.88:8830/file/Fx3kQp9TzL0aWm2Rb7Yd"
    lines = ["# 2026/09/27 12:40:00 clPlaylist::AddURI(): unknown mime type: audio/mp4",
             f"& 2026/09/27 12:48:17 Playlist add URI: {uri}",
             "# 2026/09/27 12:48:18 NAA output network timeout",
             "# 2026/09/27 12:50:02 snd_pcm_open(): Device or resource busy"]
    assert diag.classify(lines, uri)["code"] == "naa_lost"      # its own add onward
    assert diag.classify(lines)["code"] == "device_busy"        # no file: the newest


NOISE = [
    "  2026/10/02 14:33:04 NAA output network Audio IPv6 support disabled",
    "  2026/10/02 14:33:04 NAA output discovery from 0.0.0.0",
    "  2026/10/02 14:33:05 NAA output discovered 0 Network Audio Adapters",
    "# 2026/09/30 15:26:00 clUPnP::OnRequest(): clString::ToUInt(): not an integer '540.0'",
    "  2026/10/01 21:38:26 Initializing processing for matrix pipeline 83",
    "  2026/10/01 21:38:26 Matrix pipeline 83: 83 -> 83 0/1",
    "  2026/10/02 12:38:36 \tNEON64",
    '# 2026/09/01 10:00:00 clReadFLAC::ProcessTag(): invalid album gain "+4.42 dB"',
    # every open and close of the peak meter (texts from the 6.2.3 binary)
    "  2026/10/07 19:40:12 Meter connection from 192.168.1.88",
    "  2026/10/07 19:40:12 Metering started from 192.168.1.88",
    "  2026/10/07 19:41:30 Metering ended from 192.168.1.88",
]


def _write_log(path, n):
    lines = []
    for i in range(n):
        lines.append(f"& 2026/10/02 14:{i // 60:02d}:{i % 60:02d} Play (1/{i})")
        lines.extend(NOISE)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_the_local_log_is_the_running_versions_tail_without_noise(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "hqplayer_data_dir", str(tmp_path))
    (tmp_path / "settings.xml").write_text('<?xml version="1.0"?><hqplayer><log enabled="1"/></hqplayer>')
    _write_log(tmp_path / "HQPlayer6Desktop.log", 300)
    (tmp_path / "HQPlayer5Desktop.log").write_text("& 2026/01/01 00:00:00 Play (5/0)\n")
    log = diag.read_log({"kind": "local", "where": str(tmp_path)}, {"version": "6"})
    assert log["note"] is None and log["where"].endswith("HQPlayer6Desktop.log")
    assert len(log["lines"]) == diag.LOG_LINES
    assert log["lines"][-1].endswith("Play (1/299)") and log["lines"][0].endswith("Play (1/100)")
    assert not any(diag._noise(line) for line in log["lines"])


def test_logging_off_and_an_empty_mount_say_so(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "hqplayer_data_dir", str(tmp_path))
    log = diag.read_log({"kind": "local", "where": str(tmp_path)}, {"version": "6"})
    assert log["lines"] == [] and "HQPLAYER_DATA_DIR" in log["note"]
    # a Docker node beside a Desktop on a Linux host (a Pi) is told that host's folder too
    assert "on Linux and macOS ~/.hqplayer" in log["note"]
    (tmp_path / "settings.xml").write_text('<hqplayer><log enabled="0"/></hqplayer>')
    log = diag.read_log({"kind": "local", "where": str(tmp_path)}, {"version": "6"})
    assert "off" in log["note"]


def test_a_desktop_elsewhere_has_no_log_here():
    log = diag.read_log({"kind": "none", "where": None}, {})
    assert log["lines"] == [] and "%LOCALAPPDATA%" in log["note"]


def test_a_desktop_elsewhere_on_linux_is_told_where_its_log_lives():
    # Desktop 6 on Raspberry Pi OS keeps it in ~/.hqplayer, named by the major version (PI-HQP-1 §11.5)
    log = diag.read_log({"kind": "none", "where": None}, {"version": "6"})
    assert "on Linux" in log["note"] and "~/.hqplayer/HQPlayer6Desktop.log" in log["note"]
    unknown = diag.read_log({"kind": "none", "where": None}, {})
    assert "~/.hqplayer/HQPlayer<version>Desktop.log" in unknown["note"]


def test_the_embedded_log_page_is_read_and_filtered():
    body = "\n".join([*NOISE, "& 2026/10/02 12:48:17 Play (-1/0)",
                      "# 2026/10/02 12:48:18 NAA output network timeout"]).encode()

    class Page(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        log = diag.read_log({"kind": "web", "where": f"http://127.0.0.1:{srv.server_port}/log"}, {})
    finally:
        srv.shutdown()
    assert log["lines"] == ["& 2026/10/02 12:48:17 Play (-1/0)",
                            "# 2026/10/02 12:48:18 NAA output network timeout"]
    assert log["cause"]["code"] == "naa_lost"


def test_a_start_the_meter_saw_and_no_status_called_playing_is_played():
    """Frames that resumed after the take while every status HQPlayer gave stayed on its opening tick, then
    stopped: no stop of its own to judge."""
    f = {"intent": "play", "started": 99.0, "t0": 100.0, "take": 99.9, "take_at": 99.9, "end": "window",
         "error": None, "slot": 1,
         "steps": [{"ts": 100.0, "command": "Play", "result": "OK", "message": "", "attributes": {}}],
         "adds": {"count": 1, "failed": []}, "misses": [], "proxy": None, "playlist": None, "handover": None,
         "mode": "path", "ticks": [_tick(100.2, "stopped", 0)], "meter": _seen((99.0, 100.5, 110.0)),
         "closed": 111.0}
    assert diag.verdict(f)["code"] == "played"
    assert diag.verdict({**f, "meter": None})["code"] == "not_played"


def test_frames_that_run_on_unnamed_keep_the_window_open_until_they_stop():
    """A session opened after the take whose frames came at once, while the status still says stopped: HQPlayer
    sounds and has yet to say what. The window waits while they run, up to its limit, and never calls it not
    played meanwhile."""
    att = diag.Attempt(intent="play", slot=2, started=99.0)
    att.t0, att.take = 100.0, 100.0
    shown = {"sessions": [{"open": 100.3, "first": 100.4, "closed": None}],
             "runs": [{"since": 100.3, "start": 100.4, "last": 110.9, "frames": 66}]}
    att.tick(_stopped_status(), "stopped", 111.0, shown)
    assert not att.moved()
    assert att.due(111.0) is None                     # past the window: the frames still ran at the last tick
    quiet = {**shown, "runs": [{**shown["runs"][0], "last": 109.0}]}
    att.tick(_stopped_status(), "stopped", 111.5, quiet)
    assert att.due(111.5) == "window"


def test_the_meter_hears_an_entry_run_out_from_its_first_sound_after_the_take():
    """A Status that keeps the position at 0: the sound from the entry's first after the take to the last that began
    by the last playing status, its silences included, against the entry's length. Sound the take stopped, the entry a
    jump left, is none of it, nor the build before the entry's first sound."""
    last = {"ts": 112.0, "position": 0.0, "length": 12.0}
    heard = dict(take=100.0, moved=False, take_at=100.0)
    assert diag._ran_out(last, _seen((99.0, 100.5, 106.0), (106.0, 106.8, 112.2)), **heard)   # a silence inside
    assert not diag._ran_out(last, _seen((99.0, 100.5, 105.0)), **heard)                      # it stopped early
    # a page's meter heard the album before this entry, gaplessly: 3 s of the entry are no 200 s
    assert not diag._ran_out({"ts": 303.0, "position": 0.0, "length": 200.0}, _seen((0.0, 0.5, 303.0)), take=300.0,
                             moved=False, take_at=300.0)
    assert not diag._ran_out(last, _seen((99.0, 100.5, 112.2)), take=None, moved=False)
    # the entry a jump left sounded 80 ms past the take, then a 3 s build: the 10 s entry stopped 6 s in
    short = {"ts": 109.0, "position": 0.0, "length": 10.0}
    assert not diag._ran_out(short, _seen((90.0, 90.5, 100.08), (100.08, 103.0, 109.0)), **heard)
    assert diag._ran_out({**short, "ts": 111.0}, _seen((90.0, 90.5, 100.08), (100.08, 103.0, 111.0)), **heard)


def _played_ticks(*rows, length=10.0):
    """Ticks as the poller records them: (ts, state, track, position); one naming no entry has no length."""
    return [{**_tick(t, state, track, position), "length": length if state == "playing" and track else 0.0, "speed": 1.0,
             "in_fill": -1.0, "out_fill": 0.9, "tracks_total": 2, "mode": "PCM", "filter": "poly-sinc-gauss-long",
             "shaper": "TPDF", "rate": 88200} for t, state, track, position in rows]


def _select(ticks, meter):
    return {"intent": "select", "started": 99.0, "t0": 100.0, "take": 100.0, "take_at": 100.0, "end": "stopped",
            "error": None, "slot": 2,
            "steps": [{"ts": 100.0, "command": "SelectTrack", "result": "OK", "message": "", "attributes": {}}],
            "adds": {"count": 1, "failed": []}, "misses": [], "proxy": None, "playlist": None, "handover": None,
            "mode": "path", "closed": 111.0, "ticks": ticks, "meter": meter}


def test_a_position_that_moved_judges_the_end_without_the_meter():
    """Where the position moves, the meter never measures the entry from the take: the stop 6 s into a 10 s entry
    is HQPlayer's, the build before its first sound in the meter's run or not."""
    assert not diag._ran_out({"ts": 112.0, "position": 5.0, "length": 12.0}, _seen((99.0, 100.5, 112.2)), take=100.0)
    stopped_short = _seen((90.0, 90.5, 103.0), (103.0, 103.6, 109.0))     # the page's run went on into the build
    ticks = _played_ticks((103.8, "playing", 2, 0.0), (106.0, "playing", 2, 2.5), (108.5, "playing", 2, 5.0),
                          (109.5, "stopped", 0, 0.0))
    assert diag.verdict(_select(ticks, stopped_short))["code"] == "not_played"


def test_the_meters_length_of_an_entry_is_the_wall_clocks_where_the_monotonic_one_runs_slow():
    """B-285 O1: the meter's length of an entry no status saw move is a span of minutes held against the entry's
    own, so it is the wall clock's. On a VM whose monotonic clock ran 4.9 % slow (WSL2 after the host slept) a
    300 s entry that played out measured ~285 s on it — HQPlayer judged to have stopped it, not run out. Which runs
    count stays on the monotonic clock (`start`, `last`); only their length is read off the wall's."""
    ticks = _played_ticks((101.0, "playing", 2, 0.0), (200.0, "playing", 2, 0.0), (385.5, "playing", 2, 0.0),
                          (387.0, "stopped", 0, 0.0), length=300.0)
    meter = _seen((90.0, 100.5, 386.0), slow=0.049)
    run, = meter["runs"]
    assert run["last"] - run["start"] < 298.0 <= run["last_at"] - run["start_at"]     # 285.5 s, 300.2 s
    assert diag.verdict(_select(ticks, meter))["code"] == "played"
    # by the same clocks a run the wall heard short of the entry is a stop
    short = _seen((90.0, 100.5, 360.0), slow=0.049)
    assert diag.verdict(_select(ticks[:2] + [{**ticks[2], "ts": 359.5}, {**ticks[3], "ts": 361.0}], short)
                        )["code"] == "not_played"


def test_an_entry_cut_short_then_hqplayers_own_next_is_judged_on_its_own_moved_position():
    """The entry played 3 s of 10 and its stream was cut; HQPlayer's own Next went on into the next entry, whose
    Status kept its position at 0 until it stopped too. The take's entry moved: its stop is HQPlayer's."""
    ticks = _played_ticks((101.0, "playing", 2, 0.5), (102.0, "playing", 2, 1.5), (103.0, "playing", 2, 2.5),
                          (104.0, "playing", 3, 0.0), (105.5, "stopped", 0, 0.0), length=6.0)
    assert diag.verdict(_select(ticks, _seen((100.0, 100.5, 105.0))))["code"] == "not_played"


def test_a_status_of_the_entry_tapped_again_read_before_its_restart_is_no_move():
    """The owner taps the entry that plays, at 4 s: a status read after the take still shows it there; the restart's
    own Status keeps 0 to its end while the meter hears it play out."""
    ticks = _played_ticks((100.1, "playing", 2, 4.1), (101.0, "playing", 2, 0.0), (103.0, "playing", 2, 0.0),
                          (106.0, "playing", 2, 0.0), (107.5, "stopped", 0, 0.0), length=6.0)
    meter = _seen((90.0, 90.5, 100.1), (100.1, 100.9, 106.9))
    assert diag.verdict(_select(ticks, meter))["code"] == "played"


def test_a_start_whose_only_playing_status_names_no_entry_has_no_stop_to_judge():
    """HQPlayer said it plays while it opened the entry (track 0), then no status until it stopped; the meter heard
    the entry from a quiet it watched."""
    ticks = _played_ticks((100.2, "playing", 0, 0.0), (107.5, "stopped", 0, 0.0))
    assert diag.verdict(_select(ticks, _seen((99.9, 100.5, 106.5))))["code"] == "played"


def test_a_status_of_the_entry_a_jump_left_is_no_move_of_the_new_one():
    """One status after the take still names the entry left behind, far into it; the new 6 s entry's own position
    stays at 0 while the meter hears it play out: played."""
    ticks = _played_ticks((100.3, "playing", 1, 120.0), (101.0, "playing", 2, 0.0), (103.0, "playing", 2, 0.0),
                          (106.0, "playing", 2, 0.0), (107.5, "stopped", 0, 0.0), length=6.0)
    meter = _seen((90.0, 90.5, 100.1), (100.1, 100.9, 107.0))
    assert diag.verdict(_select(ticks, meter))["code"] == "played"


def test_another_apps_refused_track_is_said_in_the_nodes_words_and_is_none_of_its_plays():
    """ROON-COEX §6.1 P7: HQPlayer's log line for a rate the output family
    holds none for (Desktop 6.1.1) and a filter's rate refusal are named,
    and said in the node's words for another app's track; the attempt kept
    for it carries HQPlayer's own line and is none of the node's plays — three
    in a row are no failing run."""
    log = {"lines": ["& 2026/11/02 18:00:00 No suitable output rate for 96000, stop"], "cause": None}
    log["cause"] = diag.classify(log["lines"])
    assert log["cause"]["code"] == "no_output_rate"
    assert diag.other_reason(log) == "no output rate for 96 kHz in its output family"
    filt = {"cause": diag.classify(["& 2026/11/02 18:00:00 Requested filter not possible with this rate "
                                    "combination 44100/49152000"])}
    assert diag.other_reason(filt) == "its filter is not possible at 44.1 kHz"
    assert diag.other_reason({"cause": None}) is None
    before = len(diag.attempts())
    for _ in range(3):
        att = diag.record_other_refused("http://127.0.0.1:30000/0a/stream.raw", log,
                                        diag.other_reason(log))
    assert len(diag.attempts()) == before + 3 and diag.find(att.id) is att
    assert (att.intent, att.verdict["code"]) == ("other", "other_refused")
    assert att.verdict["sentence"] == ("HQPlayer refused the other app's track: no output rate for 96 kHz "
                                       "in its output family.")
    assert att.hqp_log["lines"] == log["lines"]
    assert diag.failing_run() is None


def test_hqplayers_no_rate_line_speaks_only_for_the_adaptive_output_rates_cause():
    """B-32: "No suitable output rate" says HQPlayer's adaptive output rate
    was on. Where the check names that cause, the verdict is its words,
    unhedged, with the line quoted; where it names only a fixed rate's cause
    (settings.xml read "not checked": stale), the line speaks alone — never
    words it contradicts — and still names the output rate's picker."""
    import hqp_rate_check as rc
    up = rc.Filter("demo-sinc-a", "2^x", True)
    line = {"cause": diag.classify(["& 2026/11/02 18:00:00 No suitable output rate for 48000, stop"])}

    def refused(adaptive, rates):
        inputs = rc.Inputs("pcm", 705600, adaptive, up, up, rates)
        return diag._rate_refused({"rate": diag.rate_facts(inputs, 48000, None), "ticks": []}, line)

    fixed = refused("not checked", (44100, 88200, 705600, 768000))
    assert (fixed["cause"], fixed["sentence"], fixed["next"]) == (
        "rate", "HQPlayer stopped on it: “No suitable output rate for 48000, stop”.",
        "Pick another output rate, or turn off adaptive output rate in HQPlayer's own settings (Output).")
    said = ("HQPlayer picks the output rate itself, up to 705.6 kHz (adaptive output rate): it lists no rate of "
            "the 48k family, and it stopped on this 48 kHz track. HQPlayer's log: “No suitable output rate for "
            "48000, stop”.")
    for adaptive in ("checked", None):        # not known: judged as grayed, and the line says it was on
        rated = refused(adaptive, (88200, 176400, 352800, 705600))
        assert (rated["cause"], rated["sentence"]) == ("rate", said)


def test_w_a_dsd_source_rate_is_named_as_the_node_names_it():
    log = {"cause": diag.classify(["& 2026/11/02 18:00:00 No suitable output rate for 2822400, stop"])}
    assert diag.other_reason(log) == "no output rate for DSD64 in its output family"
    log = {"cause": diag.classify(["& 2026/11/02 18:00:00 No suitable output rate for 96000, stop"])}
    assert diag.other_reason(log) == "no output rate for 96 kHz in its output family"

