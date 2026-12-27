"""
Comparing HQPlayer's filters by ear (AB-1; sautium-private AB-1-DESIGN,
answered in its §14–§16): a sitting plays the same passage of the track
playing through two filters with nothing to tell them apart but the filter,
and keeps the person's answers.

**The engine: "play this fragment with filter X".**

- The fragment is a FLAC cut of the track's own file
  (transcode.flac_fragment_path_for_file): the passage, faded in and out
  over 20 ms, after `lead` seconds of a mark — a tone at −126 dBFS, under
  every DAC's own noise, 24-bit always. Both sides play the very same
  samples, to the file's end.
- The sitting holds the output (PlaybackManager.hold, as the benchmark
  does): nothing else of Sautium's drives HQPlayer, no listen is recorded,
  and every surface that names the filter shows the hold's label instead.
  It drives HQPlayer on a connection of its own (the benchmark's _Link) and
  taps HQPlayer's meter stream (hqp_meter.tap), attached to the HQPlayer
  it drives for its length.
- **A start by a resume** (§15.1, §16 Q17): HQPlayer's own start after a
  Play is not stable — Play to the sound at the output moved by up to
  0.94 s in PCM and 1.4 s in SDM on the development machine's HQPlayer,
  its median with the filter (the lab run of 2026-11-17, AB-1-PROPOSAL) — and a resume from a
  pause is: 69 ms of spread in PCM, 154 ms in SDM. So a fragment is played
  into its lead and paused at once, at Play's answer (AB-2 §13 Q7):
  HQPlayer carries that Pause out before the source reaches its meter —
  32 of 32 pauses on 6.3.3 in PCM and SDM, the lab run of 2026-11-23, its
  measured behaviour, not a promise — so the pause holds at the lead's
  start whatever the meter's reader does; the build and the unstable start
  fall in the pause, unheard. It is resumed, never before the meter's
  first frame says the build is over, at the moment that gives the
  silence its length.
- **The lead's mark checks that premise** (AB-2 §13 Q8): the meter's frames
  are the source's spectra, so the lead's frames carry the mark and
  HQPlayer's own frames before the source and through a pause are exactly
  zero. A marked frame before the pause's zeros is a pause that took hold
  inside the lead: a slip that ends the sitting in words (since AB-3; the
  answers given stand) — in the warm-up it is played again. The check reads what arrived
  before the resume — the silence itself ends at the first such frame. The onset and the end are each
  frame's own time in its read (§13 Q9 (a): a read the reader came to late
  reads late — a check long, a false slip; an end late, the next silence
  long by that much; each slip's cause is recorded, BACKLOG B-140).
- **The chain plays unaligned** (the owner, 2026-12-08): each fragment —
  its warm-up's, its steps' two sides, its replays', the passage learned — as soon
  as HQPlayer can after the sound before it is out: no pause, no lead (its
  own cut: _lead), its silence its own need (the filter set and the cut
  added, the build, Play's start, HQPlayer's zeros before the source, its
  output delay), measured from the tap or the sound before it out and kept
  on the duel, never a slip; a real silence over LONG_SILENCE_S says W20.
  A switch of form cuts the passage again and reads every timing anew. What
  follows of P, the lead, the pause and the check is the pair's (the blind
  comparison keeps them).
- **The silence P is per step** (AB-2, B-131): what plays between two taps,
  every fragment of it at one P, from the filters it plays and, for a side
  played again alone (AB-3), the side it is compared with. The
  warm-up (muted: HQPlayer's volume at the bottom of its range, read back)
  plays each filter the sitting may play once and measures (search.Timing)
  its output delay `d`, from the end of the fragment before to the moment
  it may resume `start` (its pause answered and its first frame shown —
  the build in it), from its resume to its sound at the output beyond the
  lead `r`, and how long after its last sound left the output its end
  showed (`tail`). A candidate whose start is over 10 s (START_MAX_S) is
  left out; their own filter is excepted, measured again after another
  filter when its first start was (the first play may pay a build across
  rate families), and its long pauses said. So is one whose silence beside
  theirs, read from the warm-up, is over 10 s (SILENCE_MAX_S, search.need;
  AB-3 § 0.19; over it in the pair alone, out of the pair's list) — their
  own over it is kept and said, each candidate then held to its own need. The lead is LEAD_MIN_S, one for the sitting. A step's P is its slowest end, start and resume plus
  0.5 s (search.silence) — measured from where the sound before left the
  output, its last sounding frame plus its `d`, or from the person's tap
  when that came later.
- **What wakes each step** is an event: the end of the fragment before
  (Status stopped and the meter quiet — HQPlayer sends all-zero frames
  through its output delay after the music's end, then none; the lab saw
  sinc-M's run 2 s past its delay in PCM), the meter's first frame after a
  Play, its first sounding frame after the resume, an answer. The one
  timed wait is the silence itself, ended by the resume. HQPlayer has no
  push for its Status, so the sitting reads it on its connection.
- **Every silence played is checked** from the same events: the realised
  silence (the sound's onset at the output less the anchor) within 0.15 s
  in PCM and 0.3 s in SDM (Q10, Q18: the meter reads an SDM start to
  ~0.1 s at best), the pause ready before its resume and held before the
  source. A fragment that missed is played on (AB-3, the owner 2026-12-08:
  "A replay looks worse than a filter missing its window"): a resume due
  before its pause was ready goes at once, a silence off by more than the
  tolerance plays to its end, and the timings of the filter grow to cover
  what was seen (the next steps' P with them) — the slip recorded, the
  silence each side was heard after kept on its duel, and the pair's round
  with one kept uncounted. A pause that took hold inside the lead or the
  music ends the sitting in words: the answers given stand.
- **The sheet's bar follows the sound** (AB-BAR-1, 2026-12-26): each
  fragment heard has its number and the moment its sound leaves the output,
  on the sitting's clock (`sounding`); the status and the view each say it
  with that clock's time when they are made, so the page sets its bar by the
  sound, whenever and however late it reads either.
- **A play's output delay is what Status says last of it** (AB-DELAY-1,
  2026-12-28): at a play's start Status may give the delay of the filter
  before, or 0, so Status is asked until the sound is out (_play_out) and
  what the play goes by is its last answer: its silence, its check, the
  filter's timing after it. The bar goes by the sitting's figure, said with
  no answer waited for; one of a warm-up alone is corrected inside the
  filter's first play heard, and what that play confirmed or corrected
  (_mend) stands for every bar after it. The last try of a warm-up plays
  the whole passage: a lag may outlast the short cut.
- **Replays on demand** (AB-3): while a step waits for its answer, either
  side or both is played again — the pair's at the round's P at least, the
  chain's unaligned — as often as the
  person asks; an answer tapped meanwhile is taken once the replay is over.
- **The speed it may play at is read here** (AB-3, B-319, Q17; AB-4 item
  2, the owner 2026-12-09: no filter dropped on a guess): a filter with no
  mark of this build at the track's own key is a candidate, whatever its
  priors say, and the warm-up reads its speed before it plays — the
  benchmark's 120 s pink noise at the track's rate, read as a benchmark
  point is (Settle), muted and with the meter closed (metering costs
  HQPlayer work), written as a 'sitting' sample (hqp_load.write); too slow,
  dropping out or unread, it leaves with that reason. A source the
  benchmark makes no signal for (multichannel, a rate outside its entries)
  is read on a stretch of the track itself (AB-5; SPEED_CUT_MAX_S of it at
  most, a track under SPEED_CUT_S being too short). It takes a
  volume the sitting can lower and the conversion in its rate family:
  elsewhere (`no_play`) a prior measured as a mark is (a benchmark point or
  PASSIVE_COVER listens) that keeps up admits, and nothing else — across
  rate families nothing is measured during a comparison (AB-6, B-360). A mark at the key decides by the
  picker's own class (one verdict: a dropout is "no" in both). Only a
  refusal, the rate arithmetic, a missing atlas reading or a start too
  heavy leaves one out unheard; each one left out by its speed has "Try
  it", the same speed play (_try).
- **Stopped at Auto** (AB-4 item 5) the output rate is unknown: the sheet
  offers the queue's track played (the sitting then opens on the rate it
  plays at) or an output rate of HQPlayer's list, set for the sitting and
  put back at its end (`set_rate`/`before_rate` on its row, so recover puts
  it back too).
- **Earlier sittings inform, never block** (AB-4 item 1): their counted
  duels order the search (search.hint) and show as the history's lines;
  "Start again" (`fresh` on the row) forgets them from this sitting on. A
  chain with filters unheard after every axis closed asks first (phase
  `end`): keep listening, or its result.
- **The order of a sitting** (AB-5, the owner 2026-12-10): it opens on the
  passage and the form at once (phase `ready`), nothing played. The
  warm-up comes after Start, over what that choice plays (`_prepare`,
  phase `warming`): the pair's two filters, or the chain's candidates —
  chosen and ordered by what is known, dropped only on a speed measured
  here or a mark held at this key. What the chain's warm-up left out is
  said once with each one's reason and measured speed (phase `dropped`,
  ended by his tap); a second filter of the pair that cannot keep up is
  refused in words that name it. Before Start the sheet says how many
  plays getting ready takes and a range for their time, from this
  HQPlayer's own measured plays (`prep`).
- **Both forms are blind** (AB-5): a step of the chain plays the one to
  beat and the candidate as A and B, the order drawn by the search and
  kept on the duel (`second_first`), and nothing says which is his until
  the result. A pick is never written to HQPlayer's slot mid-sitting: the
  result names the filter preferred, or the lighter one "no difference"
  left, with its cost beside his, and it becomes his only by his tap
  (adopt).
- **The rate is the one that plays** (AB-5): stopped, HQPlayer's rate slot
  lists a ceiling, and under its adaptive output rate the track plays
  under it. His own filter's first play — the passage learned, its speed
  play, its timing play — says the rate; a sitting read at another is
  read again at it (`_played_at`: the context, the marks, both lists)
  before any candidate is chosen, and the sheet says so (`rate_note`).

**Who is compared, the order and the stops** are hqp_ab_search's. Only
adopt writes a filter for him, and the context's slot only (§14.5:
HQPlayer holds one filter per slot, and a test on a 96 kHz track must not
wipe the 44.1k winner).

**Put back** at the end — done, Stop, a failed focus check, a failure, the
app's shutdown — is the filter the person had, never a candidate, and the
volume they had; the hold's release mirrors the queue back. A sitting cut short before that (the process died) is put
back the next time HQPlayer answers (recover), from its row. A DSP change
in HQPlayer's own window, or another controller playing, ends a sitting as
left: nothing more is put back.

**What is kept** — hqp_ab_sittings, hqp_ab_duels and hqp_ab_slips — is the person's own
record on this node: in the node backup (life data, life_merge), never in
the sync, carry, the share export, the seed or a support bundle. No log
line at info names a filter heard or a pick.
"""

import logging
import math
import random
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import psycopg2

from db_pool import db_execute, db_query, db_query_one
from hqp_rate_check import BASE_LIMIT, Filter as RateFilter, mode_kind, refusal, same_family

from playback import hqp_ab_search as search
from playback import hqp_meter

logger = logging.getLogger(__name__)

LABEL = "Comparing filters"               # W19
LENGTH_DEFAULT_S = 10.0
LENGTH_MIN_S, LENGTH_MAX_S = 3.0, 30.0
FADE_S = 0.02                             # Q3
# Of the passage, what a warm-up play plays: it measures the starts and
# the delays, never the content
WARM_S = 1.0
# The meter's quiet that ends a fragment (with Status stopped): the meter's
# own gap between runs of sound
QUIET_S = hqp_meter.RUN_GAP_S
# Deadlines of an event that does not come: HQPlayer building (Play to its
# first frame), a sound after the resume, a tail
FIRST_FRAME_S = 90.0
# Their own filter HQPlayer does not play, or does not start within the
# benchmark's build limit, at the sitting's setting: nothing can be compared
# with it there, said at once (the live sitting of 2026-12-11)
OWN_NOT_PLAYED = "HQPlayer does not play your filter, {name}, at this setting: {why}."
OWN_SLOW_START = ("Your filter, {name}, took over a minute to start at this setting, so nothing can be "
                  "compared with it here.")

SOUND_S = 15.0
END_S = 90.0
STATUS_TICK_S = 0.25
# Between two asks of what Status says of a play while its sound is on the way
# to the output, at the meter's reads (_play_out): the pace of the lab's records
TOLD_S = 0.1
# A sound's moment is said again only where its bar could show it (of a 10 s
# passage, 0.2 % of the bar's width)
SAID_S = 0.02
# Of a play begun with no lead, the stretch its first sound's time is read
# over (_paced): HQPlayer fills its buffers at a start, so the first ~0.3 s of
# the source reach the meter at once, the first frame late by that much
PACE_S = 0.5
# How long the sitting's own link waits on one answer before it asks again on
# a new connection — but for the Pause sent at Play's answer, which HQPlayer
# answers only once the build is over: that one waits FIRST_FRAME_S, the
# bound of a build here (AB-2 §13 Q7; never the benchmark's one-minute test)
ANSWER_S = 45.0
# A warm-up play whose pause did not take hold before the source is tried
# again this often
WARM_TRIES = 3
# What a pause that landed after its resume was due adds to its filter's
# start, beside what the landing took (_slip): a repeat of the same
# lateness is covered rather than slipping at the same edge
SLIP_STEP_S = 0.1
# A sitting waiting this long for the person (a tab closed, a phone asleep)
# gives the output back: it never holds listening hostage
IDLE_S = 20 * 60
_DB_EPS = 0.05
# A play HQPlayer's Status said no output delay of (HQPlayer 5's has none)
NO_DELAY = "HQPlayer did not report its output delay (HQPlayer 6 does)"
# A HQPlayer whose pause never takes hold before the music — the first filter's
# every warm-up try, or every try of the test's first step, by the mark: the
# cause is HQPlayer's, not a filter's (AB-2 §13 Q8)
NEVER_HOLDS = ("This HQPlayer starts the music before its pause takes hold, so the timing cannot "
               "be kept — the comparison stops.")                                     # C4's kind
# The same after one held: the answers given stand (A3-9)
HELD_THEN_NOT = ("HQPlayer started the music before its pause took hold, so the comparison stops "
                 "here. Your answers are kept.")
# Stopped at Auto (AB-4, item 5): the sheet offers the two ways under it
AUTO_STOPPED = ("HQPlayer is stopped and its output rate is Auto, so the rate to compare at is not "
                "known yet. Either play the track, or choose an output rate for the comparison.")
# "Try it" (AB-4): where no speed play can read the filter, and a tried one kept
TRY_NO_PLAY = "{name} cannot be tried here: its speed cannot be measured during a comparison, as {why}."
TRIED = "{name} keeps up here, so it is in the comparison now."
TRIED_OUT = "{name} keeps up here, but it stays out: {why}"
TRY_LEFT = "{name}: {why}"
# The pair's second the warm-up after the choice left out (AB-5): named, with why
PAIR_SLOW = ("{name} cannot be compared here: it runs at {speed}× on this computer, and {line}× is "
             "what keeps up. Choose another.")
PAIR_OUT = "{name} cannot be compared here: {why}. Choose another."
# What Start's warm-up takes, said before it as a range (AB-5): a speed play
# here is the span of this HQPlayer's own (init_s + settle_s of its marks in
# the mode; _speed_play_s) — where it has none yet, the span AB-3 measured
# (AB-3-PROPOSAL § 0.2) — and a timing play a second of the passage with
# its start and its tail
SPEED_PLAY_S = (11.0, 21.0)
TIMING_PLAY_S = (2.0, 6.0)
# "Start again", said once tapped (the design session, 2026-12-09: one tap, no confirm)
FRESH = "Earlier answers here set aside: this sitting starts fresh."
# The pair's round whose pauses came out uneven (A3-7)
UNEVEN = "This round is not counted: its pauses came out uneven."
# A frame of the meter whose largest bin is above this sounds; at or below it,
# not zero, it is the lead's mark (transcode.FRAGMENT_MARK_LSB24: 2.38e-7 on
# the meter, the lab's frames and a straddling one under it) — twice the
# mark, so a 16-bit dither (bins ~1.3e-6) or a tone at -100 dBFS (5e-6) is
# sound; 0.0 exactly is HQPlayer's own all-zero frame — before the source, a
# pause, a tail — or the source's own digital silence
MARK_MAX = 5e-7

WORDS = {
    "late": "HQPlayer's timing missed it three times here, so it is left out",       # C2
    "warm_slow": "Too slow here, measured just now: {speed}×",                        # A3-12
    # AB-4: a dropout is class 'no' in the picker too, said as itself
    "drops_out": "Drops out here: it fell behind at {speed}×",
    "unread": "Its speed could not be read here just now",                          # A3-13
    "long_start": "Takes too long to start here to compare it",                      # C2: the owner's (B-131)
    "long_pause": "Its delay here makes the pause {pause} s: too long to compare by ear",  # AB-3 § 0.19, draft
    "not_measured_here": "Speed not tested on this computer · The Benchmark tests them",   # W16
    # Stopped, the rate slot's rate is across rate families from the track:
    # under an adaptive output rate HQPlayer plays another (AB-5), read at
    # his filter's first play
    "not_measured_unseen": "Its speed cannot be measured during a comparison at {out}: that is across rate "
                           "families from this track ({src}). If HQPlayer picks the rate itself, play the "
                           "passage once: the comparison follows the rate it plays at.",
    # AB-4: where no speed play can read it during a comparison
    "not_measured_no_play": "Speed not tested on this computer, and it cannot be measured during a "
                            "comparison here: {no_play}",
    # Across rate families (AB-5; measuring there is AB-6, B-360): what he
    # can do — the benchmark asks only rates of the source's family
    "not_measured_fractional": "Its speed cannot be measured during a comparison here: the track converts "
                               "across rate families ({src} → {out}). Choose an output rate of the track's "
                               "own family, or turn on adaptive output rate, and it can be.",
    "too_slow": "Too slow here: {speed}×",
    "too_slow_implied": "Too slow here: slower than at {from_rate}",
    "rate": "It would make HQPlayer stop on this track: it does not convert {src} to {out}",
    "not_in_atlas": "Not in Sautium's measurements for this context",
    "slow_start": "Over a minute to start here",
    "too_heavy": "Ended HQPlayer here",                                              # BENCH-GUARD-1 C3c
    # AB-4 (the design session, 2026-12-09): a heavy start at a prior's key
    "heavy_before": "Took too much to build at {at_src} → {at_out} on {at_engine}",
    "heavy_before_ended": "Ended HQPlayer building it at {at_src} → {at_out} on {at_engine}",
    # where no speed play can read it: a prior measured as a mark is, at its key (review round 2)
    "slow_before": "Too slow here: {here}×, read at {at_src} → {at_out} on {at_engine}, and it cannot be "
                   "measured during a comparison here: {no_play}",
    "slow_before_dropout": "Dropped out at {at_src} → {at_out} on {at_engine}, and it cannot be "
                           "measured during a comparison here: {no_play}",
    "refused": "HQPlayer refuses it at this setting",
    # HQPlayer refused its SetFilter in a warm-up of this sitting (AB-5): its own word
    "refused_now": "HQPlayer refused it just now{said}",
    "unstarted": "HQPlayer never got it going on this computer",
    "identical": "The same output as {other}, so one of them is offered.",
    "other_rate": "Left out: it plays at {rate} here, and your DAC's display would show it.",   # W18
    "listed": "HQPlayer does not list it now",
}

# Why no filter is left to compare yours with, by the reason that left out
# the most (Screened.dominant); `way`: what the sheet offers next to it
EMPTY = {
    "not_measured_here": ("No filter is speed-tested on this computer for {mode} on HQPlayer "
                          "{engine} yet: run the Benchmark, then compare."),
    "too_slow": "Every other filter is too slow here at {out}.",
    "drops_out": "Every other filter drops out here at {out}.",
    "warm_slow": "Every other filter was too slow here at {out}, measured just now.",
    "unread": "The other filters' speeds could not be read here just now.",
    "rate": "Every other filter would make HQPlayer stop on this track: none converts {src} to {out}.",
    "not_in_atlas": "No other filter is in Sautium's measurements for this context.",
    "slow_start": "Every other filter took over a minute to start here.",
    "too_heavy": "Every other filter ended HQPlayer here.",
    "heavy_before": "Every other filter took too much to build before on this computer: Try it on one "
                    "measures it now.",
    "slow_before": "Every other filter was too slow before on this computer, and none can be measured "
                   "during a comparison here.",
    "refused": "HQPlayer refuses every other filter at this setting.",
    "refused_now": "HQPlayer refused every other filter here just now.",
    "unstarted": "HQPlayer never got the other filters going on this computer.",
    "identical": "Every other filter gives the same output as yours here.",
    "other_rate": "Every other filter plays at another rate here, and your DAC's display would show it.",
    "long_start": "Every other filter takes too long to start here to compare it.",
    "long_pause": "Every other filter's delay here makes the pause too long to compare by ear.",
    "late": "HQPlayer's timing missed every other filter here, so none is left to compare.",
    "listed": "HQPlayer lists no other filter now.",
}
EMPTY_WAY = {"not_measured_here": "benchmark"}
# Across rate families the Benchmark is no way on (it asks only rates of the
# source's family): what he can do instead (AB-5; B-360)
EMPTY_UNSEEN = ("HQPlayer's rate slot lists {out}, across rate families from this track ({src}), where no "
                "filter's speed can be measured during a comparison. Play the passage once: if HQPlayer "
                "picks another rate as it plays, the comparison follows it.")
EMPTY_ACROSS = ("No filter's speed is known on this computer for {src} → {out}, and none can be measured "
                "during a comparison: the track converts across rate families. Choose an output rate of "
                "the track's own family, or turn on adaptive output rate, then compare.")
# Why a speed play cannot read a filter during a comparison here (AB-4: said
# with "Try it" where no play can read it)
NO_PLAY = {"fractional": "the track converts across rate families",
           "source": "the benchmark has no test signal for this track's format, and the track is too "
                     "short to measure on",
           "fixed": "HQPlayer's volume is fixed"}
# A source the benchmark makes no signal for (multichannel, a rate outside
# its entries) has its speed read on the track itself (AB-5, Q5): a stretch
# from the passage's start, as long as the benchmark's signal where the track
# is (SPEED_CUT_MAX_S) — a track under SPEED_CUT_S, Settle's cap after its
# first seconds with room for a start, is too short to read on
SPEED_CUT_S = 30.0
SPEED_CUT_MAX_S = 120.0


class Refused(RuntimeError):
    """Why a sitting cannot start, in words for the person; `code` for the
    sheet where it offers something (fixed_volume: Go on)."""

    def __init__(self, words: str, code: Optional[str] = None, way: Optional[str] = None,
                 rates: Optional[List[Dict[str, Any]]] = None):
        super().__init__(words)
        self.code = code
        self.way = way
        # code 'auto_rate': HQPlayer's output rates the sheet offers (AB-4, item 5)
        self.rates = rates


def _pair_out(name: str, why: str) -> str:
    """The pair's refusal of a second: a reason's words, written for a row
    of a list, joined into its sentence."""
    why = why.rstrip(".")
    why = why[len("Left out: "):] if why.startswith("Left out: ") else why
    if why[1:2].islower():
        why = why[0].lower() + why[1:]
    return PAIR_OUT.format(name=name, why=why)


class _FilterRefused(Refused):
    """HQPlayer answered the SetFilter for `name` with an error: that
    filter's own refusal, which a warm-up lets it leave on. Every other
    refusal there is HQPlayer's, or their own filter's, and ends the
    sitting (review round 2)."""

    def __init__(self, name: str, said: str):
        super().__init__(f"HQPlayer refused the filter ({said})")
        self.name, self.said = name, said


class _OwnRefused(Refused):
    """HQPlayer's answer for their own filter at the sitting's setting — it
    does not play it, or not within a minute: nothing can be compared with
    it here, whatever was tapped (a "Try it" plays theirs first too)."""


class _BuiltStopped(Refused):
    """HQPlayer came out of a build's silence stopped: the speed play is
    made again, once, as a benchmark's point is; twice is HQPlayer's own
    failure, no filter's."""


class _SlowStarted(Exception):
    """A warm-up's timing play of a candidate that did not start within the
    bound: marked, left out and waited out by then (_slow_start) — nothing
    played, the warm-up goes on."""


class _Stopped(Exception):
    """The person stopped the sitting, or the app is stopping."""


class _Left(Exception):
    """HQPlayer was changed or taken by someone else: nothing more is put back
    (AB-1 §2.4). `taken`: another controller plays through it — the filter
    the sitting set may still be playing (AB-4, O6)."""

    def __init__(self, why: str, taken: bool = False):
        super().__init__(why)
        self.taken = taken


TAKEN = "another controller is playing through HQPlayer"
# What a step's two fragments are called, in the order heard, in both forms
# (AB-5: the chain blind, the pair's 1 and 2 renamed with it)
SIDES = ["A", "B"]


class _Rekeyed(Exception):
    """Their filter played at another output rate than the sitting was read
    at (an adaptive output rate, AB-5): the context is read again at it, and
    what was being warmed for the old one is not played."""


class _WarmLate(Exception):
    """A warm-up play whose pause did not take hold before the source (its
    `cause`: 'mark' — a marked frame before the pause's zeros — or 'music',
    the music before its resume): played again."""

    def __init__(self, cause: str):
        super().__init__(cause)
        self.cause = cause


@dataclass
class Played:
    out_onset: float            # its sound at the output (time.monotonic())
    end_out: float              # its last sound at the output
    ended: float                # its end showed: Status stopped, the meter quiet
    timing: Optional[search.Timing] = None
    gap: Optional[float] = None         # the silence it was heard after (not the warm-up's)
    slipped: bool = False               # that silence missed


_lock = threading.Lock()
_sitting: Optional["Sitting"] = None
# A put-back HQPlayer answered and did not take, by sitting row: what it
# refused last, (the filter, the volume) — the same refusal twice closes the
# row (_refused_again)
_refusals: Dict[int, Tuple[Optional[str], Optional[float]]] = {}
# Sitting rows a put-back is under way for (_recover), as the benchmark's:
# a switch away meanwhile leaves the row to that put-back's end
_putting: set = set()


def current() -> Optional["Sitting"]:
    return _sitting


def running() -> bool:
    """A sitting going: over once it has ended — before its hold's release,
    as the benchmark's job is closed before its output goes back, so the
    attach that takes the output back puts back a row the sitting still
    owes (recover)."""
    s = _sitting
    return s is not None and s.thread is not None and s.thread.is_alive() and s.ended is None


# -- the context of the track playing ------------------------------------------------

def context_of(kind: str, nx: int, x1: int, src_rate: int, rate_out: int) -> Dict[str, Any]:
    """The three facts a sitting is kept under (§14.6): the mode, the slot
    the track runs (running_slot: the 1x one under 50 kHz when it is set)
    and whether the conversion leaves the source's rate family."""
    slot = "1x" if x1 is not None and x1 >= 0 and src_rate < BASE_LIMIT else "nx"
    return {"mode": kind, "slot": slot, "fractional": not same_family(rate_out, src_rate),
            "src_rate": src_rate, "rate_out": rate_out}


def atlas_key(slot: str, src_rate: int) -> Tuple[str, int]:
    """The atlas's context for a slot and a source family, and its source
    rate: the app subset measures PCM at 44.1k and 48k for 1x, 88.2k and
    96k for Nx — the axes are read there for every source of the family."""
    fam44 = src_rate % 11025 == 0
    if slot == "1x":
        return ("1x-44.1k-705.6k", 44100) if fam44 else ("1x-48k-768k", 48000)
    return ("nx-88.2k-705.6k", 88200) if fam44 else ("nx-96k-768k", 96000)


def context_words(ctx: Dict[str, Any]) -> str:
    from hqp_atlas import rate_name
    return (f"{ctx['mode'].upper()} {ctx['slot']} · {rate_name(ctx['src_rate'])} → "
            f"{rate_name(ctx['rate_out'])}" + (" · converted across rate families"
                                               if ctx["fractional"] else ""))


def picks(endpoint_id: int, engine: str, ctx: Dict[str, Any]) -> Dict[str, int]:
    """"your pick · N" (§14.5): in how many sittings of this context each
    filter ended as their champion or won the pair — their own record, never
    a ranking: no list is sorted by it."""
    rows = db_query("""
        SELECT picked, count(*)::int AS n FROM hqp_ab_sittings
         WHERE hqp_endpoint_id = %(e)s AND engine = %(g)s AND mode = %(m)s::hqp_ab_mode
           AND slot = %(s)s::hqp_ab_slot AND fractional = %(f)s
           AND ended IN ('done', 'stopped', 'left') AND picked IS NOT NULL
         GROUP BY picked
    """, {"e": endpoint_id, "g": engine, "m": ctx["mode"], "s": ctx["slot"], "f": ctx["fractional"]})
    return {r["picked"]: r["n"] for r in rows}


# -- the door ------------------------------------------------------------------------

def open_sitting(form: str, second: Optional[str] = None, *,
                 fixed_volume_ok: bool = False, rate: Optional[int] = None) -> Dict[str, Any]:
    """The door's tap: read the track and HQPlayer, screen the filters and
    start the sitting's thread — open on the passage and the form, its
    warm-up after Start (AB-5). `rate`: the
    output rate (HQPlayer's index) the person chose for a stopped HQPlayer at
    Auto — the sitting sets it and puts Auto back at its end (AB-4, item 5).
    Raises Refused."""
    global _sitting
    if form not in ("chain", "pair"):
        raise Refused("Choose Find my filter or Two filters, blind")
    from playback.manager import manager
    # Before the lock: an output switch holds the manager's while it takes it
    # (left_by_person)
    try:
        manager.attach_hqplayer()
    except ConnectionError as e:
        raise Refused(str(e))
    with _lock:
        if running():
            raise Refused("A comparison is already going on")
        s = Sitting.read(form, second, fixed_volume_ok, rate)
        _sitting = s
        s.start()
    return s.view()


def command(name: str, sitting: Optional[str] = None, **args) -> Dict[str, Any]:
    """A tap on the sheet, handed to the sitting's thread — `sitting` the
    key of the one the sheet shows: a sheet left from one before (another
    device's) acts on no later one."""
    s = _sitting
    if s is None or (sitting is not None and sitting != s.key):
        raise Refused("No comparison is going on")
    if name == "close":
        return close(sitting)
    if name == "answer" and args.get("answer") not in ("a", "b", "same"):
        raise Refused("Answer A, B or no difference")
    if (name in ("try", "fresh") and s.phase != "ready") or (name == "go" and s.phase != "dropped"):
        raise Refused("Not now: the comparison is not waiting for that")
    if name == "replay" and args.get("side") not in ("first", "second", "both"):
        raise Refused("Play again which one?")
    if not s.ask(name, args):
        raise Refused("Not now: the comparison is not waiting for that")
    return s.view()


def close(sitting: Optional[str] = None) -> Dict[str, Any]:
    """The sheet closed: a sitting still going stops (put back), and its
    result is let go — only the one the sheet showed (`sitting`, its key)."""
    global _sitting
    s = _sitting
    if s is not None and sitting is not None and sitting != s.key:
        return {"phase": "idle"}
    if s is not None and s.thread is not None and s.thread.is_alive():
        if running():
            s.ask("stop", {})
        s.thread.join(30)       # through its hold's release: the door opens again after it
    with _lock:
        if _sitting is s and not running():
            _sitting = None
    return {"phase": "idle"}


def view() -> Dict[str, Any]:
    s = _sitting
    return s.view() if s is not None else {"phase": "idle"}


def shutdown(timeout: float) -> None:
    """The app is stopping: a sitting stops and puts HQPlayer back within
    `timeout`; one that cannot is put back at the next answer (recover)."""
    s = _sitting
    if s is None or s.thread is None or not s.thread.is_alive():
        return
    s.halt()
    s.thread.join(timeout)


# What a put-back HQPlayer did not take (_refusal): the filter, the volume,
# the output rate a sitting set at Auto
_Refusal = Tuple[Optional[str], Optional[float], bool]


class Sitting:
    def __init__(self) -> None:
        self.thread: Optional[threading.Thread] = None
        self.key = uuid.uuid4().hex
        self.was_playing = False
        self.tapped_at = 0.0
        self._cv = threading.Condition()
        self._asks: deque = deque()
        self._stopping = False
        self._halting = False
        self._reads: List[Tuple[float, float, Tuple[float, ...]]] = []
        self.seq = 0
        # The sheet opens on the passage and the form (AB-5): the warm-up
        # comes after the choice
        self.phase = "ready"
        self.ahead = False
        self.row: Optional[int] = None
        self.ended: Optional[str] = None
        self.note: Optional[str] = None
        self.say: Optional[Dict[str, Any]] = None
        # The fragment under way: `which` None while it is silent yet, then
        # its side, its number among the sitting's plays, when its sound
        # leaves the output on the sitting's clock (`at_s`) and for how long
        self.sounding: Optional[Dict[str, Any]] = None
        self.plays = 0
        # Each fragment as the sitting timed it, once its sound showed
        # (_fragment): the anchor its silence is measured from, the resume,
        # its sound at the output, the P it was played at, and whether its
        # silence missed — a silence is checked against the sitting's own
        # events (B-119)
        self.fragments: List[Dict[str, float]] = []
        self.result: Optional[Dict[str, Any]] = None
        self.timings: Dict[str, search.Timing] = {}
        self.lead_s = search.LEAD_MIN_S
        # The P of the step playing or last played (AB-2: per step), None
        # before the first; the longest one played, for the row
        self.silence_s: Optional[float] = None
        self.gaps: List[float] = []
        # The last sound of a replay out, while an answer waits (_answered)
        self.heard_out: Optional[float] = None
        self.longest: Optional[float] = None
        # Their filter's first warm-up start was over the cap with no other
        # filter played after it: measured again after the next one (§3.2)
        self._own_again = False
        self.slipped = 0
        self.learned = 0              # plays of the passage since it or the form changed
        self.learn_total = 0
        self.warmed = (0, 0)
        self.chain: Optional[search.Chain] = None
        self.pair: Optional[search.Pair] = None
        self.step_view: Optional[Dict[str, Any]] = None
        self.set_now: Optional[str] = None
        self.sending: Optional[str] = None
        self.refused: Optional[_Refusal] = None
        self.link = None
        self._halt = threading.Event()
        # A Stop, or the app's stop: what ends the one wait that asks
        # HQPlayer in a loop of its own, a build's silence (_outlast)
        self._quit = threading.Event()
        self._tokens: Tuple[str, ...] = ()
        # What the sitting waits for an answer to: one answer (or the end's
        # choice) a window, taken under the condition (ask)
        self._open_for: Optional[str] = None
        # A fragment's pause took hold before the source at least once (§13 Q8);
        # one of the test's: only there is the source due before the resume,
        # so only there can the check see a pause that did not
        self._held = False
        self._answers = 0         # duels answered: A3-9 says they stand
        self._slip_n = 0
        self.left_rates: Dict[str, int] = {}
        # HQPlayer's own word for one it refused in a warm-up (refused_now)
        self.left_said: Dict[str, str] = {}
        # Find my filter cannot start for a reason only choosing its pool finds (_chain_pool)
        self._pool_refused: Optional[Refused] = None
        self._steps = 0                         # the chain's steps played, checks among them
        self._long_said = False
        # the pause a filter left with, by the form whose bound it passed
        self.left_pauses: Dict[str, Dict[str, float]] = {"pair": {}, "chain": {}}
        # A replay playing: the next is taken once it is over (ask)
        self._replaying = False
        # The speed plays under way (the warm-up's line, A3-10), and the
        # filters a speed play read — or could not
        self.measuring: Optional[Dict[str, Any]] = None
        # HQPlayer silent in a build, for the sheet: 'long' while a speed play
        # waits it out, 'left' once a candidate left for it and the sitting
        # waits for HQPlayer's answer, 'own' where it was their own filter
        self.building: Optional[str] = None
        self._speed_read: set = set()
        # Every filter a reason took out of this sitting since it opened
        self._gone: set = set()
        # Where a speed play can verify a prior (_priors), and each prior read
        self.end_view: Optional[Dict[str, Any]] = None
        self.earlier: List[dict] = []
        # filters "Try it" took into the chain this sitting (heard first)
        self.tried: List[str] = []
        self.verifies = False
        self.no_play: Optional[str] = None
        self.priors: Dict[str, Dict[str, Any]] = {}
        # What the warm-up after the choice left out, each with its reason
        # as measured (AB-5): said once before the first step
        self.dropped: List[Dict[str, Any]] = []
        self._said_dropped = 0
        self._preparing = False
        # Warm-ups under way that lowered the volume: the outermost puts it back
        self._lowered = 0
        # The rate HQPlayer played their filter at, where it is not the one
        # its rate slot lists (an adaptive output rate): said on the sheet
        self.rate_note: Optional[str] = None

    # -- reading the door -------------------------------------------------------------

    @classmethod
    def read(cls, form: str, second: Optional[str], fixed_volume_ok: bool,
             rate: Optional[int] = None) -> "Sitting":
        from playback import hqp_link
        from playback.manager import manager
        from hqplayer_client import PlaybackState
        import hqp_library
        b = manager.active
        if b is None or b.id != "hqplayer":
            raise Refused("Comparing filters needs HQPlayer as the audio output")
        if manager.held is not None:
            raise Refused(f"{manager.held['label']} — compare once it gives the output back")
        link = hqp_link.chosen()
        busy = link.busy()
        if busy is not None:
            raise Refused(f"{busy}. Compare once it answers again.")
        ep = hqp_library.driven_endpoint()
        if ep is None:
            raise Refused("This HQPlayer is not registered yet — try again once it has played")
        # What it reads may be the last sitting's candidate, lowered: that is
        # put back first, never taken for the person's own — asked before
        # anything is read, so a put-back under way is never read half done
        if owed(ep["id"]) is not None:
            recover(ep["id"], link)
            raise Refused("Sautium is still putting HQPlayer back from the last comparison — "
                          "compare again in a moment")
        try:
            with link.asking() as c:
                info, st, status = c.get_info(), c.get_state(), c.get_status()
                modes, rates, filters = c.get_modes(), c.get_rates(), c.get_filters()
                shapers, vr = c.get_shapers(), c.volume_range()
        except (hqp_link.Building, hqp_link.NotAnswering, hqp_link.Dropped) as e:
            raise Refused(f"{e}. Compare once it answers again.")
        except (BrokenPipeError, ConnectionError, OSError):
            raise Refused(hqp_link.NOT_ANSWERING)
        if None in (info, st, status, modes, rates, filters, shapers):
            raise Refused("HQPlayer did not report its state — try again")
        if b.reads_foreign(status):
            raise Refused("Another controller is playing through HQPlayer — compare once "
                          "Sautium is its source again")
        s = cls()
        s.form = form
        s.ep = ep
        s.engine = s.ep.get("hqp_engine") or info.get("engine") or ""
        s.track = _track(manager)
        s.was_at = min(max(float(manager.latest_status.get("position") or 0.0), 0.0),
                       max(s.track["length"] - LENGTH_DEFAULT_S, 0.0))
        # Where the queue stood: the hold's release leaves it there, stopped
        # (§2.4 — the sitting's own position, never a candidate's playlist)
        from playback.base import Spot
        here = manager.spot()
        s.spot = None if here is None else Spot(here.slot, here.position, False)
        s.from_s, s.length_s = s.was_at, min(LENGTH_DEFAULT_S, s.track["length"])
        mode_name = next((m["name"] for m in modes if m["index"] == st["mode"]), None)
        kind = mode_kind(mode_name) or mode_kind(status.active_mode)
        if kind is None:
            raise Refused("HQPlayer's mode follows the source — choose PCM or SDM to compare")
        playing = status.state in (PlaybackState.PLAYING, PlaybackState.PAUSED)
        s.was_playing = playing
        # The rate is the one that plays (AB-5): read off a play, or the rate
        # slot's where this machine's HQPlayer says its output rate is fixed
        s.rate_seen = bool(playing and status.active_rate) or _rate_fixed()
        rate_out = (status.active_rate if playing and status.active_rate
                    else next((r["rate"] for r in rates if r["index"] == st["rate"]), 0))
        # Stopped at Auto, the output rate is unknown until a track plays: one
        # way or the other (AB-4, item 5) — the queue's track played, or a
        # rate chosen here, which the sitting sets and puts back at its end
        # (never under the source's own rate: HQPlayer stops a track it would
        # have to convert down)
        s.set_rate, s.before_rate = None, st["rate"]
        if not rate_out and rate is not None:
            rate_out = next((r["rate"] for r in rates if r["index"] == rate
                             and r["rate"] >= s.track["rate"]), 0)
            if not rate_out:
                raise Refused("HQPlayer does not list that output rate now — choose another")
            s.set_rate = rate
        if not rate_out:
            from hqp_atlas import rate_name
            raise Refused(AUTO_STOPPED, code="auto_rate",
                          rates=[{"index": r["index"], "rate": r["rate"], "words": rate_name(r["rate"])}
                                 for r in sorted(rates, key=lambda r: r["rate"])
                                 if r["rate"] >= s.track["rate"]])
        s.vr, s.volume = vr, st["volume"]
        s.mute = _mute_level(vr, st["volume"])
        if (vr is None or not vr["enabled"]) and not fixed_volume_ok:
            raise Refused("HQPlayer's volume is fixed, so you will hear short bursts while "
                          "it gets ready.", code="fixed_volume")      # W5
        s.state, s.lists = st, {"filters": filters, "shapers": shapers, "rates": rates, "modes": modes}
        s.index = {f["name"]: f["index"] for f in filters}
        s.before_nx, s.before_x1 = st["filterNx"], st["filter1x"]
        names = {f["index"]: f["name"] for f in filters}
        s.ctx = context_of(kind, st["filterNx"], st["filter1x"], s.track["rate"], rate_out)
        s.tolerance = search.TOLERANCE_S[kind]
        own_index = st["filter1x"] if s.ctx["slot"] == "1x" else st["filterNx"]
        if own_index not in names:
            raise Refused("HQPlayer did not name the filter it runs — try again")
        s.before = {"nx": names.get(st["filterNx"]), "1x": names.get(st["filter1x"])}
        shaper = next((x["name"] for x in shapers if x["index"] == st["shaper"]), "")
        s._screened_by = (names[own_index], shaper, mode_name or kind.upper())
        s.speed_play_s = _speed_play_s(ep["id"], s.engine, s._screened_by[2])
        s.atlas, s.screened, s.second_list, s.champion = _screen(s, filters, *s._screened_by)
        s.yours = s.champion.name
        s.picks = picks(s.ep["id"], s.engine, s.ctx)
        s.second = None
        if form == "chain":
            s._chain_pool()
        else:
            s._choose_second(second)
        return s

    def _chain_refusal(self) -> Optional[Refused]:
        """Why Find my filter cannot start here, before any answer — read at
        the open and by the view, so a filter "Try it" took in opens it
        (review round 3)."""
        if self.atlas is None:
            return Refused("Find my filter comes with Sautium's measurements of HQPlayer's "
                           "filters.", code="chain")                                            # W15
        if self.champion.at is None:
            return Refused("Find my filter needs your filter in Sautium's measurements for "
                           "this context; Two filters, blind works without them.", code="chain")
        if not self.screened.candidates:
            # Nothing to compare with before any answer: why, never the answers
            words, way = self._empty(self.screened)
            return Refused(words, code="chain", way=way)
        return None

    def _chain_pool(self, fresh: bool = False) -> None:
        """The chain's search and the pool warmed up front. The context's
        earlier answers order it and its earlier winners are heard first
        (AB-4) — none of it once the person started again (`fresh`)."""
        self._pool_refused = None
        refused = self._chain_refusal()
        if refused is not None:
            raise refused
        s = search.Search(self.screened.candidates, self.champion,
                          universe=[f for f in self.all_filters if f.at is not None])
        self.earlier = [] if fresh else _earlier(self.ep["id"], self.ctx)
        mine = [d for d in self.earlier if d["engine"] == self.engine]
        search.hint(s, mine, winners=[d["second_name"] for d in reversed(self.earlier)
                                      if d["answer"] == "second" and d["swapped"]])
        # what he tried in this sitting is heard first, a fresh start or not
        s.first = list(dict.fromkeys(self.tried + s.first))
        pool = search.pool(s)
        if not pool:
            # Every candidate reads as yours on all three axes here: kept for
            # the view, which no list of reasons says it to
            self._pool_refused = Refused(EMPTY["identical"], code="chain")
            raise self._pool_refused
        # What the first answers reach is warmed up front; the search runs on
        # every candidate, the rest warmed as the answers reach it (Q15)
        self.search, self.pool = s, pool

    def _empty(self, screened: search.Screened) -> Tuple[str, Optional[str]]:
        """Why a list has no filter to compare with, by the reason that left
        out the most, and the way it offers (the Benchmark's, for filters
        not speed-tested here)."""
        from hqp_atlas import rate_name
        reason = screened.dominant() or "listed"
        across = reason == "not_measured_here" and self.ctx["fractional"]
        words = ((EMPTY_ACROSS if self.rate_seen else EMPTY_UNSEEN) if across
                 else EMPTY.get(reason, EMPTY["listed"]))
        return (words.format(
                    mode=self.ctx["mode"].upper(), engine=self.engine or "this engine",
                    src=rate_name(self.ctx["src_rate"]), out=rate_name(self.ctx["rate_out"])),
                None if across else EMPTY_WAY.get(reason))

    def _choose_second(self, second: Optional[str]) -> None:
        if second is None:
            self.second = None
            return
        if second not in {f.name for f in self.second_list.candidates}:
            why = next((r for r, names in self.second_list.left_out.items() if second in names), None)
            raise Refused(_pair_out(second, self._reason_words(why, second, **self._left_with(second, True))
                                    if why else "HQPlayer does not list it now"))
        self.second = second

    # -- the thread ---------------------------------------------------------------------

    def start(self) -> None:
        self.thread = threading.Thread(target=self._run, daemon=True, name="hqp-ab")
        self.thread.start()

    def ask(self, name: str, args: Dict[str, Any]) -> bool:
        """Hand a tap to the thread. An answer, or the end's choice, is taken only
        while the sitting waits for one, and only one: a second device's,
        or a late duplicate, never answers a step it did not hear."""
        with self._cv:
            if name in ("answer", "end"):
                if self._open_for != name:
                    return False
                self._open_for = None
                # when it was tapped: a chain's next silence starts there, or
                # where a replay it waited for was last heard (_answered)
                args = {**args, "at": time.monotonic()}
            if name == "replay":
                # While the step waits for its answer and nothing plays: the
                # answer stays open through it (Q9)
                if self._open_for != "answer" or self._replaying:
                    return False
                self._replaying = True
            if name == "stop":
                self._stopping = True
                self._quit.set()
            self._asks.append((name, args))
            self._cv.notify_all()
            return True
        # A Stop never interrupts the link: a command it cut would have gone
        # out unanswered (a Play HQPlayer carries out, unpaused, while the
        # put-back reconnects), and every wait of the sitting wakes on it
        # anyway. Only the app's stop (halt) interrupts. A Stop during a
        # build waits for its end: the Pause's answer holds the link until
        # then, and HQPlayer answers no put-back sooner (review round 2, L2).

    def halt(self) -> None:
        self._halt.set()
        self._quit.set()
        with self._cv:
            self._halting = self._stopping = True
            self._cv.notify_all()
        if self.link is not None:
            self.link.interrupt()

    def _publish(self) -> None:
        from playback.manager import manager
        self.seq += 1
        manager.update_hold(phase=self.phase, seq=self.seq, **self._sounds_when())

    def _sounds(self, which: Optional[str], out_onset: float) -> None:
        """A fragment's sound shown on the meter, said with when it leaves
        the output — and again, the same play, where Status says a truer
        output delay than the one it was reckoned by (_play_out)."""
        if not (self.sounding and self.sounding["which"]):
            self.plays += 1
        self.sounding = {"which": which, "play": self.plays, "at_s": round(out_onset, 3),
                         "length_s": self.length_s}
        self._publish()

    def _sounds_when(self) -> Dict[str, Any]:
        """What the sheet's bar needs, in the status and the view alike: the
        fragment under way and the sitting's clock now, which its `at_s` is
        on — how far off its sound is, or how long ago it began."""
        return {"sounding": self.sounding, "clock_s": round(time.monotonic(), 3)}

    def _run(self) -> None:
        from playback.manager import manager
        from playback.hqp_benchmark import _Link, _Lost, _Reopened
        try:
            with manager.hold("ab", LABEL, spot=self.spot):
                self._publish()
                link = _Link(self._halt.wait, answer_s=ANSWER_S)
                link.c.waits["Pause"] = FIRST_FRAME_S
                if not link.connect():
                    self._finish("failed", "HQPlayer is not answering")
                    return
                self.link = link
                ended, note, taken = "failed", None, False
                try:
                    self._open_row()
                    self._tap(link)
                    ended, note = self._sitting()
                except _Left as e:
                    ended, note, taken = "left", str(e), e.taken
                except (_Stopped, _Lost, _Reopened, Refused) as e:
                    # A Stop wakes a read waiting on HQPlayer by dropping its
                    # connection: what that read raised is the Stop's
                    if self._halting:
                        ended, note = "failed", "the app stopped"
                    elif self._stopping:
                        ended, note = "stopped", self.note       # "left waiting" (IDLE_S)
                        self._stopped_result()
                    else:
                        ended, note = "failed", str(e) or type(e).__name__
                        going = self.chain or self.pair
                        if self.phase == "testing" and going is not None and going.duels:
                            # HQPlayer failed inside the test: what was answered
                            # shows as a Stop's does, with why it ended
                            self._stopped_result()
                            # a whole sentence of its own, or HQPlayer's word after ours
                            self.say = {"line": note if note in (HELD_THEN_NOT, NEVER_HOLDS)
                                        else f"The comparison stopped: {note}"}
                except Exception as e:      # the thread's boundary: recorded, never lost
                    logger.exception("Comparison failed")
                    ended, note = "failed", f"{type(e).__name__}: {e}"
                finally:
                    try:
                        hqp_meter.meter.untap(self)
                        own = ended
                        put = False
                        if ended != "left":
                            try:
                                put = self._put_back()
                            except _Left as e:
                                ended, note, taken = "left", str(e), e.taken
                        if taken:
                            self._note_left_on()
                        if not put and self.refused is not None and self.row is not None:
                            _refused_again(self.row, self.refused)      # the first of two
                        self._close_row(ended, put, own)
                    finally:
                        self.link = None
                        link.close()
                if ended == "left" and self.result is not None:
                    # another controller holds HQPlayer: no pick is offered to write
                    self.result = {**self.result, "make": False}
                elif not put and self.result is not None and (self.refused is None or self.refused[0] is not None):
                    # HQPlayer did not take their filter back — silent (recover's,
                    # at its next answer) or refusing it: the result says which,
                    # and offers no pick. A volume or a rate alone refused is
                    # the report's: their filter is back
                    owed = {**self.result, "make": False,
                            "owed": "silent" if self.refused is None else "refused"}
                    if owed["form"] == "chain" and owed["picked"] is None:
                        owed["head"] = f"Nothing was preferred to your filter, {self.yours}."
                    self.result = owed
                self._finish(ended, note)
        except Exception as e:              # the output could not be lent
            logger.warning("Comparison did not start: %s", e)
            self._finish("failed", str(e))

    def _note_left_on(self) -> None:
        """Another controller took HQPlayer: nothing is written to it (AB-1
        §2.4), but a filter the sitting set in place of their own is named
        on the row — owed back on his tap alone, the notice
        hqplayer.ab_left_on offering it (AB-4 O6, the design session
        2026-12-09)."""
        if self.set_now is not None and self.set_now != self.yours:
            self._note_row(left_on=self.set_now)

    def _stopped_result(self) -> None:
        """Stop during the test shows what was answered so far, as the end of
        a sitting does (the step owed its answer is not counted) — the
        chain's with the same offer of its winner so far (AB-5)."""
        if self.chain is not None:
            self.chain.stop()
            self.end_view = None
            # his own first even where every axis had its answer (left waiting on "Keep listening")
            self.result, self.phase = self._chain_result(self.chain, cut=True), "result"
        elif self.pair is not None and self.pair.duels:
            self.pair.stop()
            self.result, self.phase = self._pair_result(self.pair), "result"

    def _finish(self, ended: str, note: Optional[str]) -> None:
        """Said once the sitting is over, before its hold's release: the
        status that release pushes tells the sheet to read the end."""
        from playback.manager import manager
        self.ended, self.note = ended, note
        if self.phase not in ("result", "break"):
            self.phase = "ended"
        self.sounding = None
        self.step_view = None
        logger.info("Comparison ended: %s%s", ended, f" ({note})" if note else "")
        self.seq += 1
        if manager.held is not None and manager.held.get("by") == "ab":
            manager.update_hold(phase=self.phase, seq=self.seq, **self._sounds_when())
        else:
            # It never held the output: no hold's release will say it ended
            manager.publish_status()

    def _tap(self, link) -> None:
        """The meter of the HQPlayer it drives, attached for the sitting:
        the hold detached the backend's (hqp_meter.detach), whose next
        attach takes it back."""
        self.tapped_at = time.monotonic()
        att = hqp_meter.meter.attach(link.c.host, link.c.port + 1)
        hqp_meter.meter.tap(self, att, self._on_read)

    def _on_read(self, at: float, hop: float, levels: Tuple[float, ...]) -> None:
        with self._cv:
            self._reads.append((at, hop, levels))
            self._cv.notify_all()

    # -- what the person asked ------------------------------------------------------------

    def _open(self, kind: str) -> None:
        """An answer (or the end's choice) is taken from now — set
        before the sheet is told, so the first tap it allows is never refused."""
        with self._cv:
            self._open_for = kind

    def _take(self, wanted: Sequence[str]) -> Tuple[str, Dict[str, Any]]:
        """The next tap among `wanted`, waited for; Stop at any moment, and
        IDLE_S with none ends the sitting as stopped."""
        idle = time.monotonic() + IDLE_S
        got = None
        with self._cv:
            try:
                while True:
                    if self._stopping:
                        raise _Stopped()
                    while self._asks:
                        name, args = self._asks.popleft()
                        if name in wanted:
                            got = name
                            return name, args
                    left = idle - time.monotonic()
                    if left <= 0:
                        self._stopping = True
                        self.note = "left waiting"
                        raise _Stopped()
                    self._cv.wait(left)
            finally:
                if got != "replay":         # a replay keeps the answer open (ask)
                    self._open_for = None

    # -- the sitting --------------------------------------------------------------------

    def _sitting(self) -> Tuple[str, Optional[str]]:
        link = self.link
        link("stop")
        if self.set_rate is not None:
            self._set_rate(self.set_rate)
        self.lead_s = _lead(self.form)
        self._cut()
        self._note_row(lead_s=self.lead_s)
        # What the person was listening to plays out its tail first: its
        # all-zero frames would be taken for the first play's own
        self._end(theirs=True)
        self._publish()
        while True:
            name, args = self._take(("learn", "passage", "form", "begin", "try", "fresh"))
            self.say = None
            if name == "passage":
                self._passage(float(args["from_s"]), float(args["length_s"]))
            elif name in ("form", "try", "fresh"):
                try:
                    if name == "form":
                        self._form(args["form"], args.get("second"))
                    elif name == "try":
                        self._try(args["filter"])
                    else:
                        self._fresh()
                except _OwnRefused:
                    raise
                except Refused as e:
                    # A form this sitting cannot take, a filter it cannot try, a
                    # fresh start with nothing to hear: said on the sheet; the
                    # sitting goes on as it was — at its first screen, which
                    # is set here, where it goes on, never by what failed
                    self.say = {"line": str(e)}
                    self.phase = "ready"
                except _Rekeyed:
                    # "Try it" found HQPlayer playing at another rate: the
                    # lists are that rate's now, said by its line (rate_note)
                    self.phase = "ready"
            elif name == "learn":
                self._learn()
            elif self.form == "pair" and self.second is None:
                self.say = {"line": "Choose the filter to compare yours with"}
            elif self._prepare():
                break
            self._publish()
        self._note_row(form=self.form)
        return self._test_chain() if self.form == "chain" else self._test_pair()

    def _prepare(self) -> bool:
        """The warm-up, after the choice and over what it plays (AB-5, the
        owner 2026-12-10). Their own filter first: the rate it plays at is
        the sitting's (_played_at), read before any candidate is chosen.
        Then the pair's second, or the chain's pool; what its own measured
        speed, start or rate leaves out is kept with its reason (`dropped`).
        False, said on the sheet, when nothing is left to compare with: the
        pair's second left (another is chosen), or every candidate of the
        chain. A chain that lost some says which before its first step."""
        self.dropped, self._said_dropped = [], 0
        self._lower()           # refused, it is the sitting's end: nothing here to undo
        self._preparing = True
        self.phase = "warming"
        try:
            ready = self._warm_chosen()
        finally:
            self._preparing = False
            self._unmute()
        if not ready:
            # the first screen again, with its line — never on a failure: the
            # sitting is ending then, and shows its warm-up until it has
            self.phase = "ready"
        self._said_dropped = len(self.dropped)
        if ready and self.dropped:
            self.phase = "dropped"
            self._publish()
            self._take(("go",))
        return ready

    def _warm_chosen(self) -> bool:
        while True:
            if self.form == "pair":
                if self.second is None:
                    # cleared by the rate their filter played at (_played_at), which said so
                    self.say = self.say or {"line": "Choose the filter to compare yours with"}
                    return False
                others = [self.second]
            else:
                if "pool" not in self.__dict__:
                    try:
                        self._chain_pool()
                    except Refused as e:
                        self.say = {"line": str(e)}
                        return False
                others = self.pool
            try:
                self._warm([self.yours] + others)
                break
            except _Rekeyed:
                self.dropped = []       # of the rate it does not play at
        if self.form == "pair":
            return self.second is not None      # left: said by its reason (_leave)
        if not self.screened.candidates or not self.pool:
            # nothing left to hear: none at all, or only ones that read as theirs
            self.say = {"line": self._empty(self.screened)[0] if not self.screened.candidates
                        else EMPTY["identical"]}
            self.__dict__.pop("pool", None)
            self.__dict__.pop("search", None)
            return False
        return True

    def _played_at(self, rate: int) -> bool:
        """The rate their filter played at is the context's (AB-5, Q1):
        a stopped HQPlayer's rate slot is only a ceiling under an adaptive
        output rate. Where it played another, the context is read again at
        it — the family, what a speed play can read, every filter's mark —
        before any candidate is chosen, and the sheet says so. True when it
        was."""
        if not rate:
            return False
        self.rate_seen = True
        if rate == self.ctx["rate_out"]:
            return False
        from hqp_atlas import rate_name
        listed = self.ctx["rate_out"]
        logger.info("Comparison: HQPlayer plays at %s Hz, its rate slot lists %s Hz", rate, listed)
        self.ctx = context_of(self.ctx["mode"], self.before_nx, self.before_x1, self.track["rate"], rate)
        self._note_row(fractional=self.ctx["fractional"])
        own, shaper, mode_name = self._screened_by
        self.atlas, self.screened, self.second_list, self.champion = _screen(
            self, self.lists["filters"], own, shaper, mode_name)
        self.picks = picks(self.ep["id"], self.engine, self.ctx)
        self._speed_read, self._gone, self.tried = set(), set(), []
        self.left_rates, self.left_pauses = {}, {"pair": {}, "chain": {}}
        self.timings = {n: t for n, t in self.timings.items() if n == self.yours}
        self.left_said = {}
        self.dropped, self._said_dropped = [], 0       # of the rate it does not play at
        if self.second is not None and self.second not in {f.name for f in self.second_list.candidates}:
            if self.form == "pair":
                self.say = {"line": f"{self.second} is not in the list at {rate_name(rate)}: choose again."}
            self.second = None
        self.__dict__.pop("pool", None)
        self.__dict__.pop("search", None)
        self._pool_refused = None
        self.earlier = _earlier(self.ep["id"], self.ctx)
        if self.form == "chain":
            # chosen again at the rate that plays: what Start warms, and the
            # time it says. A refusal is the first screen's (chain.refused:
            # _chain_refusal, or the one _chain_pool kept)
            try:
                self._chain_pool()
            except Refused as e:
                logger.info("Comparison: Find my filter cannot start at %s Hz (%s)", rate, e)
        self.rate_note = (f"HQPlayer plays this track at {rate_name(rate)}, not {rate_name(listed)}: "
                          f"the comparison is at {rate_name(rate)}.")
        return True

    def _cut(self) -> None:
        """The passage and the warm-up's play of it, cut at the sitting's lead."""
        from streaming import transcode
        from playback.hqp_benchmark import _signal_uri
        t = self.track
        at = t["offset"] + self.from_s
        self.cut = _signal_uri(_path(transcode.flac_fragment_path_for_file(
            t["path"], at, self.length_s, lead=self.lead_s, fade=FADE_S)))
        self.warm_cut = _signal_uri(_path(transcode.flac_fragment_path_for_file(
            t["path"], at, min(WARM_S, self.length_s), lead=self.lead_s, fade=FADE_S)))
        # How HQPlayer's Status names them: by the proxy token, the URL's last part
        self._tokens = tuple(u.rsplit("/", 1)[-1] for u in (self.cut, self.warm_cut))

    def _passage(self, from_s: float, length_s: float) -> None:
        length_s = min(max(length_s, LENGTH_MIN_S), LENGTH_MAX_S, self.track["length"])
        self.from_s = min(max(from_s, 0.0), self.track["length"] - length_s)
        self.length_s = length_s
        self.learned = 0
        self._cut()
        self._note_row(from_s=self.from_s, length_s=self.length_s)

    def _form(self, form: str, second: Optional[str]) -> None:
        """Another form, or another second. Nothing plays for it: what the
        choice plays is warmed up once the test is started (AB-5). A refusal
        — the chain's — leaves the sitting as it was."""
        if form == "chain" and "pool" not in self.__dict__:
            self._chain_pool()
        if form == "pair":
            self._choose_second(second)
        self.learned = 0
        if form != self.form:
            # The chain plays with no lead and no pause, the pair with
            # both (2026-12-08): another cut, and every timing read again
            self.timings = {}
            self.form = form
            self.lead_s = _lead(form)
            self._cut()
            self._note_row(lead_s=self.lead_s)

    def _refused_now(self, e: _FilterRefused) -> bool:
        """A filter HQPlayer refused to set in a warm-up (at Start, or
        between two steps: said with the result) leaves the sitting, with
        HQPlayer's own word. False for their own: that is the sitting's
        end."""
        if e.name == self.yours:
            return False
        self.left_said[e.name] = e.said
        self._leave("refused_now", e.name, said=e.said)
        return True

    def _try(self, name: str) -> None:
        """"Try it" on a filter left out by its speed (AB-4, item 2): its
        speed read now by the warm-up's speed play, which decides — kept, it
        is a candidate of both forms, and the chain hears it first; too slow
        or dropping out, it is left out again with what the play read."""
        reason = next((r for scr in (self.screened, self.second_list)
                       for r, names in scr.left_out.items() if name in names), None)
        if reason is None:
            raise Refused(f"{name} is not left out of this comparison")
        if reason not in search.TRYABLE:
            raise Refused(f"{name} cannot be tried here: "
                          + self._reason_words(reason, name, **self._left_with(name, False)))
        if not self.verifies:
            raise Refused(TRY_NO_PLAY.format(name=name, why=self.no_play))
        had = (list(self.all_filters), {r: list(ns) for r, ns in self.second_list.left_out.items()},
               {r: list(ns) for r, ns in self.screened.left_out.items()}, set(self._speed_read),
               set(self._gone), dict(self.left_rates), {k: dict(v) for k, v in self.left_pauses.items()})
        f = replace(self._filter(name), speed=None, klass=None, owed=True, dropout=False, asked=None)
        self.all_filters = [f if x.name == name else x for x in self.all_filters]
        for scr in (self.screened, self.second_list):
            for r in list(scr.left_out):
                if name in scr.left_out[r]:
                    scr.left_out[r].remove(name)
                if not scr.left_out[r]:
                    del scr.left_out[r]
        self._speed_read.discard(name)
        self._gone.discard(name)
        self.left_rates.pop(name, None)
        for pauses in self.left_pauses.values():
            pauses.pop(name, None)
        try:
            self._warm([self.yours, name], leaving=False)
        except Refused:
            # HQPlayer refused it, or its timing kept missing: listed again
            # with its reason before (review round 3)
            (self.all_filters, self.second_list.left_out, self.screened.left_out, self._speed_read,
             self._gone, self.left_rates, self.left_pauses) = had
            raise
        if name in self._gone:
            # the play left it out: why, said where he tapped (review round 3)
            why = next((r for scr in (self.screened, self.second_list)
                        for r, names in scr.left_out.items() if name in names), None)
            if why is not None:
                self.say = {"line": TRY_LEFT.format(
                    name=name, why=self._reason_words(why, name, **self._left_with(name, False)))}
            return
        f = self._filter(name)
        atlas = self.atlas is not None
        # Kept up: each list's own rules then, as at the open (review round
        # 2) — its speed outranked the rate and an identical output to his
        pair = search.seconds([f], self.champion, atlas=atlas)
        chain = search.screen([f], self.champion, atlas=atlas)
        # an identical group is heard once in the chain: one of it already a
        # candidate stands for it
        if not chain.left_out and f.group is not None and any(
                c.group == f.group for c in self.screened.candidates):
            chain.left_out, chain.candidates = {"identical": [name]}, []
        # its pauses too long beside his for the pair alone (`long_pause`,
        # read by the play): left out of the pair's list already
        in_pair = False
        if not any(name in names for names in self.second_list.left_out.values()):
            in_pair = bool(pair.candidates)
            for reason, names in pair.left_out.items():
                self.second_list.leave(reason, name)
            self.second_list.candidates = sorted(self.second_list.candidates + pair.candidates,
                                                 key=lambda x: x.name.casefold())
        for reason, names in chain.left_out.items():
            self.screened.leave(reason, name)
        if chain.candidates:
            self.screened.candidates.append(f)
            self.tried.append(name)
            if "search" in self.__dict__:
                self.search.add(f, first=True)
                if name not in self.pool:
                    self.pool.append(name)
        if in_pair or chain.candidates:
            self.say = {"line": TRIED.format(name=name)}
        else:
            reason = next(iter(chain.left_out or pair.left_out))
            self.say = {"line": TRIED_OUT.format(name=name, why=self._reason_words(reason, name))}

    def _fresh(self) -> None:
        """"Start again" (AB-4, item 1): this context's earlier answers are
        forgotten — as hints too — from this sitting on; the chain's search
        starts with none."""
        self._note_row(fresh=True)
        self.earlier = []
        if "pool" in self.__dict__:
            self._chain_pool(fresh=True)
        self.say = {"line": FRESH}

    # -- the warm-up --------------------------------------------------------------------

    def _warm(self, names: List[str], leaving: bool = True) -> None:
        """Each filter not warmed yet played once, muted, its timing
        measured; one at another output rate than their own is left out
        (Q8), and a candidate whose start is over START_MAX_S (B-131) —
        their own is excepted: it defines the sitting. A play after one at
        another rate would pay the switch back in its start: their own plays
        once between, unmeasured. A filter a speed play is owed
        (_needs_speed) has it first, and one too slow, unread or at another
        rate leaves before its timing is played. Between two steps of a test
        (Q15, `_ahead`) the test's screen stays: its progress line says it
        (`ahead`). A candidate HQPlayer refuses to set leaves with HQPlayer's
        word and the rest goes on (`leaving`; a "Try it" hears the refusal
        itself) — inside the warm-up, so those it timed before are still
        held to the pause's bound at its end."""
        owed = [n for n in names if self._needs_speed(n)]
        names = [n for n in names if n not in self.timings]
        if not names and not owed:
            return
        self._lower()           # refused, nothing here is changed yet
        phase = self.phase
        self.ahead = phase == "testing"
        if phase == "ready":
            self.phase = "warming"
        self.warmed = (0, len(names))
        self._publish()
        from playback import hqp_benchmark as bench
        done = left = gone = False
        try:
            switched = False
            if owed:
                self._speeds(owed, leaving)
                names = [n for n in names if n not in self._gone]
                # one read at another rate: the next play would pay the switch back
                switched = any(n in self.left_rates for n in owed)
            # In a drawn order, theirs first: the order of the candidates is the
            # search's, and with a fixed volume the person hears the warm-up
            others = [n for n in names if n != self.yours]
            names = [n for n in names if n == self.yours] + random.sample(others, len(others))
            # Their first start may pay a build across rate families that no
            # fragment pays (the warm-up's first play follows whatever HQPlayer
            # held): over the cap, it is measured again after another filter —
            # at this warm-up's end, or after the next one's first play
            if self._own_again and others and self.yours not in names:
                names.append(self.yours)
            others_now = bool(others)
            self.warmed = (0, len(names))
            self._publish()
            ended = time.monotonic()
            if switched and names:
                ended = self._settle_on_own(ended)
            i = 0
            while i < len(names):
                name = names[i]
                i += 1
                refused = False
                for tried in range(1, WARM_TRIES + 1):
                    try:
                        played = self._fragment(name, None, warm=True, since=ended,
                                                whole=tried == WARM_TRIES)
                        break
                    except _WarmLate as e:
                        untold = e.cause == "untold"
                        ended = time.monotonic()
                    except _FilterRefused as e:
                        if not (leaving and self._refused_now(e)):
                            raise
                        refused = True      # nothing played: the slot is as it was
                        break
                    except _SlowStarted:
                        # left, HQPlayer answering again: its rate unknown,
                        # the next pays no switch
                        refused = True
                        ended = self._settle_on_own(time.monotonic())
                        break
                else:
                    if not self._held and not untold:
                        raise Refused(NEVER_HOLDS)
                    if name == self.yours and name in self.timings:
                        self._own_again = False     # its re-measure: the first timing stands
                        self.warmed = (i, len(names))
                        continue
                    if name == self.yours:
                        raise Refused(NO_DELAY if untold else
                                      "HQPlayer's timing kept missing your filter here, so it cannot "
                                      "be compared")
                    self._leave("late", name)
                    ended = self._settle_on_own(ended)   # its rate unknown: the next pays no switch
                    continue
                if refused:
                    self.warmed = (i, len(names))
                    continue
                ended = played.ended
                own_rate = (self.timings[self.yours].rate if self.yours in self.timings
                            else played.timing.rate)
                if played.timing.rate != own_rate:
                    self.left_rates[name] = played.timing.rate
                    self._leave("other_rate", name, rate=played.timing.rate)
                    ended = self._settle_on_own(ended)
                    continue
                if name != self.yours and played.timing.start > search.START_MAX_S:
                    self._leave("long_start", name)
                elif name == self.yours and name in self.timings:
                    # its start again, after another filter's play: the rest stands
                    self.timings[name] = replace(self.timings[name], start=played.timing.start)
                    self._own_again = False
                else:
                    self.timings[name] = played.timing
                    if name == self.yours:
                        # before the re-key: a first play that paid a build is
                        # measured again whichever key the warm-up goes on at
                        self._own_again = played.timing.start > search.START_MAX_S
                        if self._played_at(played.timing.rate):
                            raise _Rekeyed()
                        if self._own_again and others_now:
                            names.append(self.yours)
                self.warmed = (i, len(names))
                self._publish()
            self._bound_pauses([n for n in names if n != self.yours])
            done = True
            self.phase = phase
        except _Left:
            left = True             # what plays is another controller's: never stopped
            raise
        except bench._Lost:
            # Gone, or silent in a build still (a Stop cut its wait): nothing
            # is asked of it here — a Stop would wait its answer out and take
            # this failure's place. Their volume is the put-back's.
            gone = True
            raise
        finally:
            try:
                if not gone:
                    if not done and not left:
                        # Cut short: what still plays stops before the volume comes back
                        self.link("stop")
                    self._unmute()
            finally:
                # the phase it came from is set back by what goes on from
                # there (above; a refusal the first screen says: _sitting) —
                # a failure that ends the sitting shows the warm-up until then
                self.ahead = False

    def _bound_pauses(self, names: List[str]) -> None:
        """A candidate whose silence beside their filter passes
        SILENCE_MAX_S leaves (AB-3 § 0.19) — read once the warm-up is over,
        their start measured again by then. Their own over the bound is kept
        and said (`own_long`): beside it every candidate would pass, so each
        is held to its own need alone. The pair's round plays two resumes and
        an end, the chain's step one of each: one over it in the pair alone
        leaves the pair's list, the chain's need may be within (M1)."""
        own = self.timings[self.yours]
        own_long = self._need(own, own) > search.SILENCE_MAX_S
        for name in names:
            if name not in self.timings:
                continue
            t = self.timings[name]
            pause = self._need(t, t) if own_long else self._need(own, t)
            if pause > search.SILENCE_MAX_S:
                del self.timings[name]
                self.left_pauses[self.form][name] = pause
                self._leave("long_pause", name, whole=self.form == "chain", pause=pause)

    def _need(self, a: search.Timing, b: search.Timing) -> float:
        return search.need(a, b, self.form, self.lead_s)

    # -- the speed plays (AB-3) ---------------------------------------------------------

    def _filter(self, name: str) -> search.Filter:
        return next(f for f in self.all_filters if f.name == name)

    def _needs_speed(self, name: str) -> bool:
        """Owed a speed play: where one can verify a prior, a filter with no
        mark of this build at the track's own key (one a prior admitted, or
        their own), not read yet in this sitting (Q1)."""
        return (self.verifies and name not in self._speed_read
                and self._filter(name).klass is None)

    def _speeds(self, names: List[str], leaving: bool) -> None:
        """Each filter's speed read as a benchmark point is — the benchmark's
        signal at the track's rate (_speed_source), Settle fed a <Status/> a
        tick — with the meter closed, then tapped again for the timing
        plays."""
        uri = self._speed_source()
        token = uri.rsplit("/", 1)[-1]
        if token not in self._tokens:
            self._tokens += (token,)        # Status naming it is the sitting's own
        self.measuring = {"done": 0, "of": len(names)}
        self._publish()
        hqp_meter.meter.detach()
        try:
            for i, name in enumerate(names):
                try:
                    self._read_speed(name, self._speed(name, uri, token))
                except _FilterRefused as e:
                    if not (leaving and self._refused_now(e)):
                        raise
                self.measuring["done"] = i + 1
                self._publish()
        finally:
            self.measuring = self.building = None
            self._tap(self.link)
        self._end()

    def _speed_source(self) -> str:
        """What a speed play plays: the benchmark's signal at the track's
        rate — or, for a source it makes none for, a stretch of the track
        itself from the passage's start (SPEED_CUT_MAX_S of it at most)."""
        from playback import hqp_benchmark as bench
        from streaming import transcode
        t = self.track
        if bench.measurable(t["rate"], t.get("channels") or 2):
            return bench._signal_uri(bench.ensure_signal(t["rate"]))
        length = min(SPEED_CUT_MAX_S, t["length"])
        at = t["offset"] + min(self.from_s, t["length"] - length)
        return bench._signal_uri(_path(transcode.flac_fragment_path_for_file(
            t["path"], at, length, lead=0.0, fade=FADE_S)))

    def _building(self, long: bool) -> None:
        """HQPlayer is silent building a filter past LONG_BUILD_S (True), and
        answered again (False): the sheet says the first while it lasts."""
        self.building = "long" if long else None
        self._publish()

    def _speed(self, name: str, uri: str, token: str) -> Dict[str, Any]:
        """One filter on the signal until Settle decides: its verdict
        (hqp_benchmark.Settle.feed), or `failed` with why — by the
        benchmark's own standard: a play that stops without having moved is
        started again, once, and only one that stops again is HQPlayer's
        answer for that filter (the design session, 2026-12-10: a transient
        stop takes no candidate out). `at_play` marks those answers, as the
        benchmark's point does: any other failure is no filter's own.

        HQPlayer answers nothing while it builds a heavy filter (153 s for
        poly-sinc-long-mp to DSD256 at the live sitting of 2026-12-11): that
        silence is no failure of the link here. It is waited out as a
        benchmark point's is, by the benchmark's own wait and limit
        (_outlast, BUILD_LIMIT_S) — past it the play is `unstarted` and
        `silenced`, HQPlayer silent still (_read_speed). A Stop ends that
        wait at its next ask (the link is not interrupted for it: at most
        its answer wait later); their filter's put-back is then a silent
        HQPlayer's to take, owed until its next answer (recover)."""
        try:
            return self._speed_play(name, uri, token)
        except _BuiltStopped:
            return self._speed_play(name, uri, token)

    def _speed_play(self, name: str, uri: str, token: str) -> Dict[str, Any]:
        from hqplayer_client import PlaybackState
        from playback import hqp_benchmark as bench
        link = self.link
        self._set(name)
        link("playlist_add", uri, clear=True)
        settle = bench.Settle(time.monotonic(), line=self.line)

        def outlast():
            try:
                return bench._outlast(link, settle, self._building, cancel=self._quit)
            except bench._Reopened as e:
                raise _BuiltStopped(str(e)) from e

        def read():
            try:
                return link("get_status")
            except bench._Silent:
                return outlast()

        def play() -> bool:
            try:
                return bool(link("play"))
            except bench._Silent:
                outlast()       # taken before HQPlayer fell silent: it carries it out once free
                return True

        def refused() -> Dict[str, Any]:
            return {"failed": f"HQPlayer did not play it ({link.refusal()})", "at_play": True,
                    "why": f"it refused to play it ({link.refusal()})"}
        try:
            if not play():
                return refused()
            stopped = misses = 0
            replayed = False
            while True:
                self._pause(bench.TICK_S)
                status = read()
                if status is None:
                    misses += 1
                    if misses >= 5:
                        # HQPlayer's own failure, no filter's: nothing leaves on it
                        raise Refused(f"HQPlayer stopped reporting its status: {link.refusal()}")
                    continue
                misses = 0
                if status.state != PlaybackState.STOPPED and status.uri and token not in status.uri:
                    raise _Left(TAKEN, taken=True)
                stopped = stopped + 1 if status.state == PlaybackState.STOPPED and not settle.moved else 0
                if stopped and not replayed and (settle.playing is not None or stopped >= bench.STOP_TICKS):
                    replayed, stopped = True, 0
                    if not play():
                        verdict = refused()
                        break
                    continue
                if stopped >= bench.STOP_TICKS:
                    verdict = {"failed": "HQPlayer stopped it again without playing", "at_play": True,
                               "why": "it stopped without playing — its log says why"}
                    break
                verdict = settle.feed(time.monotonic(), status)
                if verdict is not None:
                    break
        except bench._Silenced as e:
            return {"failed" if settle.moved else "unstarted": str(e), "silenced": e}
        link("stop")
        return verdict

    def _outwait(self, mark: Optional[int], silence, own: bool) -> None:
        """HQPlayer is silent still in a build past the limit, and nothing
        can be asked of it until it answers — the next play no more than
        their filter's put-back: waited out as the benchmark waits a build
        (_outlast, with no limit: the build's own length is the bound, a
        Stop ends it), a connection that flapped under it included — the
        same wait going on (`silence`: the limit's, with what it had seen
        by then). How the silence ended is kept on the mark, as a point's
        build_end is: answered — or HQPlayer gone, or restarted out of the
        build, which ends the sitting ("too heavy here"). `own`: it is
        their own filter, and the sitting ends once HQPlayer answers — said
        so while it waits."""
        from playback import hqp_benchmark as bench
        from playback import hqp_load
        self.building = "own" if own else "left"
        self._publish()
        try:
            status = bench._outlast(self.link, bench.Settle(time.monotonic(), build_limit=math.inf),
                                    cancel=self._quit, after=silence)
        except bench._Ended as e:
            if mark is not None:
                hqp_load.slow_start_ended(mark, "ended", e.silent_s)
            # the link's own failure to the sitting's thread: no "Try it" goes on after it
            raise bench._Lost(str(e)) from e
        except bench._Reopened:
            status = None       # built, and stopped at the build's end: it answers
        finally:
            self.building = None
        if mark is not None:
            hqp_load.slow_start_ended(mark, "answered", time.time() - silence.began)
        self._publish()
        self._ours(status)

    def _ours(self, status) -> None:
        """What plays once HQPlayer answers again is the sitting's own —
        another controller's Play, queued in the silence, is theirs."""
        from hqplayer_client import PlaybackState
        if (status is not None and status.state != PlaybackState.STOPPED and status.uri
                and not any(t in status.uri for t in self._tokens)):
            raise _Left(TAKEN, taken=True)

    def _read_speed(self, name: str, v: Dict[str, Any]) -> None:
        """A speed play's verdict: written as the key's sample (source
        'sitting'), the filter classed by it — too slow or dropped out, it
        leaves (warm_slow); unread, it leaves (unread). Their own stays
        either way: it defines the sitting."""
        from playback import hqp_benchmark as bench
        from playback import hqp_load
        silence = v.get("silenced")
        if "failed" in v and not v.get("at_play"):
            if isinstance(silence, bench._Ended):
                # gone, or restarted, under a play that ran: the link's own
                # failure — a "Try it" does not go on against it either
                raise bench._Lost(v["failed"])
            # Stopped, starved or silent once it ran (Settle: "not the DSP
            # falling behind"): the benchmark measures such a point again,
            # and here it is HQPlayer's failure, no filter's
            raise Refused(f"A filter's speed could not be measured: {v['failed']}")
        if silence is not None:
            self._slow_start(name, silence, why=v["unstarted"])
            return
        self._speed_read.add(name)
        if "speed" not in v or v.get("status") is None:
            # as the benchmark's: a speed with no status that named its source
            # is no reading (an Embedded's Status without src_rate)
            logger.info("Comparison: a speed play read nothing (%s)",
                        v.get("failed") or v.get("unstarted") or "no source reported")
            if name != self.yours:
                self._leave("unread", name)
            elif v.get("at_play"):
                # HQPlayer's answer for their own filter at this setting: no
                # timing play of it would start either
                raise _OwnRefused(OWN_NOT_PLAYED.format(name=name, why=v["why"]))
            elif "unstarted" in v:
                raise _OwnRefused(OWN_SLOW_START.format(name=name))
            return
        played = v["status"].active_rate
        sample = replace(hqp_load.Sample.of(v["status"], self.state, endpoint_id=self.ep["id"]),
                         source="sitting", process_speed=round(v["speed"], 4),
                         output_fill=v["out_fill"], input_fill=v["in_fill"], dropout=v["dropout"],
                         settled=v["settled"], init_s=v["init_s"], settle_s=v["settle_s"],
                         speed_lo=v["lo"], speed_hi=v["hi"])
        hqp_load.write(sample)
        if name == self.yours and self._played_at(played):
            raise _Rekeyed()
        if name != self.yours and played and played != self.ctx["rate_out"]:
            # At another output rate than theirs (W18): its mark is of the
            # key it played at, and no timing play is spent on it
            self.left_rates[name] = played
            self._leave("other_rate", name, rate=played)
            return
        speed = round(v["speed"], 2)
        klass = ("no" if v["dropout"] or speed < self.line["no"]
                 else "tight" if speed < self.line["ok"] else "ok")
        new = replace(self._filter(name), speed=speed, klass=klass, owed=False, dropout=bool(v["dropout"]))
        self.all_filters = [new if f.name == name else f for f in self.all_filters]
        for screened in (self.screened, self.second_list):
            screened.candidates = [new if f.name == name else f for f in screened.candidates]
        if "search" in self.__dict__:
            self.search.by_name[name] = new
        if name == self.yours:
            self.champion = new
        elif klass == "no":
            self._leave("drops_out" if v["dropout"] else "warm_slow", name)

    def _slow_start(self, name: str, silence, *, why: str) -> None:
        """A start past its bound — a speed play HQPlayer was silent in past
        the benchmark's build limit, or a timing play it was silent in still
        at FIRST_FRAME_S: this build's own answer at this key, kept as the
        benchmark keeps a point's (hqp_load.slow_start) — measured, never
        predicted — so no later sitting asks it again. The filter leaves
        with that reason and the sitting goes on once HQPlayer answers;
        their own ends it — then too, so that their filter is put back by
        an HQPlayer that answers — and so does HQPlayer gone, or restarted,
        in that build. `silence`: the bound's (hqp_benchmark._Silenced)."""
        from playback import hqp_benchmark as bench
        from playback import hqp_load
        own, shaper, mode_name = self._screened_by
        logger.info("Comparison: %s did not start within its bound (%s)", name, why)
        mark = hqp_load.slow_start(
            self.ep["id"], mode=mode_name, matrix_profile=self.state.get("matrix_profile") or None,
            convolution=bool(self.state.get("convolution")), rate_out=self.ctx["rate_out"], filter=name,
            shaper=shaper, src_rate=self.ctx["src_rate"], src_channels=self.track.get("channels") or 2)
        if isinstance(silence, bench._Ended):
            if mark is not None:
                hqp_load.slow_start_ended(mark, "ended", silence.silent_s)
            raise bench._Lost(why)      # as _outwait's: HQPlayer's failure, the sitting's end
        if name != self.yours:
            self._speed_read.add(name)
            self._leave("slow_start", name)
        self._outwait(mark, silence, own=name == self.yours)
        self.link("stop")
        if name == self.yours:
            raise _OwnRefused(OWN_SLOW_START.format(name=name))
        if self._stopping:
            raise _Stopped()        # tapped as HQPlayer answered: no next play is begun

    def _first(self, name: str, played_at: float, unbuilt: bool, asked: bool = False) -> float:
        """The passage's first frame on the meter, FIRST_FRAME_S from Play.
        The first play of a filter in a sitting (`unbuilt`: a warm-up's, the
        passage learned) may be a build nobody measured — one whose speed is
        known skips its speed play, where such a build is met otherwise
        (_speed). HQPlayer silent through the bound is that build's own
        answer, kept (_slow_start) — by one rule in both forms: an ask
        whose answer wait ends at the bound goes unanswered. The pair's is
        its Pause, sent at Play's answer (`asked`); the chain's a Status,
        asked once no frame can come before the link's own wait is over and
        waiting what is left of the bound, as _outlast bounds its asks.
        With no frame at the bound from an HQPlayer that answered within
        it, what it says then decides, never the meter's silence alone (a
        late frame or a source slow to come makes it too). It answers that
        it is still building (an Embedded: hqp_benchmark._building): the
        benchmark's `unstarted`, which an output that stopped starting
        anything answers too — the filter leaves this sitting and nothing
        is kept (_still_building). Answering and playing, its frame is
        waited for a little longer: a start that long is the timing's to
        say (long_start). Stopped, or playing with nothing on its meter, is
        as before; silent now, it did not start either."""
        from hqplayer_client import PlaybackState
        from playback import hqp_benchmark as bench
        what, link = "frame of the passage", self.link

        def frame():
            return self._first_frame(played_at)

        def left() -> float:
            return FIRST_FRAME_S - (time.monotonic() - played_at)
        if not unbuilt:
            return self._wait(frame, FIRST_FRAME_S, what)
        if not asked:
            try:
                return self._wait(frame, left() - link.c.timeout, what)
            except Refused:
                pass
            # Play was answered within the link's wait, so at least that
            # much of the bound is left for this ask
            link.c.waits["Status"] = left()
            try:
                link("get_status")
            except bench._Silent:
                self._not_started(name, played_at)
            finally:
                link.c.waits.pop("Status", None)
        try:
            # the pair's from its Pause's answer, which a build held: as long
            # as it always had for the frame after it
            return self._wait(frame, FIRST_FRAME_S if asked else left(), what)
        except Refused:
            try:
                status = link("get_status")
            except bench._Silent:
                self._not_started(name, played_at)
            if status is None or status.state == PlaybackState.STOPPED:
                raise
            self._ours(status)
            if bench._building(status):
                self._still_building(name)
            return self._wait(frame, SOUND_S, what)

    def _not_started(self, name: str, played_at: float) -> None:
        """Silent at a timing play's bound: the wait that goes on is the
        play's own, from its Play."""
        from playback import hqp_benchmark as bench
        why = f"HQPlayer answered nothing {FIRST_FRAME_S:.0f} s after Play"
        self._slow_start(name, bench._Silenced(why, time.time() - (time.monotonic() - played_at),
                                               (played_at, self.link.c.losses, False)), why=why)
        raise _SlowStarted()

    def _still_building(self, name: str) -> None:
        logger.info("Comparison: HQPlayer was still building %s %.0f s after Play", name, FIRST_FRAME_S)
        self.link("stop")
        if name == self.yours:
            raise _OwnRefused(OWN_SLOW_START.format(name=name))
        self._leave("long_start", name)
        raise _SlowStarted()

    def _settle_on_own(self, since: float) -> float:
        """Their filter played once, unmeasured: after a filter at another
        rate (or of a rate unknown) the next play would pay the switch back
        in its start (review round 1, M4)."""
        try:
            return self._fragment(self.yours, None, warm=True, since=since).ended
        except _WarmLate:
            return time.monotonic()

    def _leave(self, reason: str, name: str, whole: bool = True, **kw) -> None:
        """Out of the sitting, whichever form asked for it, said with its
        reason; `whole` False, out of the pair's list alone (a pause only
        the pair's round makes too long: review round 1, M1)."""
        if whole:
            self._gone.add(name)
            if self.form == "chain" and (self._preparing or self.phase == "testing"):
                # said before the first step; one the answers reached later
                # (_ahead), with the result
                slow = reason == "warm_slow"
                self.dropped.append({"name": name, "why": self._reason_words(reason, name, **kw),
                                     "speed": self._filter(name).speed if slow else None,
                                     "line": self.line["no"] if slow else None})
        for screened in (self.screened, self.second_list) if whole else (self.second_list,):
            if name not in sum(screened.left_out.values(), []):
                screened.leave(reason, name)
            screened.candidates = [f for f in screened.candidates if f.name != name]
        if whole and name in self.__dict__.get("pool", []):
            self.pool.remove(name)
        # in place: a chain going searches the same one
        if whole and "search" in self.__dict__ and name in self.search.pool:
            self.search.pool.remove(name)
        if self.second == name:
            self.second = None
            if self.form != "pair":
                return          # chosen under the other form before: the chain's list says it
            # The pair's second, after the choice: refused naming it and why
            # (AB-5, the owner 2026-12-10) — its own speed where that is why
            f = self._filter(name)
            self.say = {"line": (
                PAIR_SLOW.format(name=name, speed=f"{f.speed:.1f}", line=f"{self.line['no']:.1f}")
                if reason == "warm_slow" and f.speed is not None
                else _pair_out(name, self._reason_words(reason, name, **kw)))}

    def _lower(self) -> None:
        """The warm-up's level, once for the warm-ups one inside another
        (the one after the choice plays theirs, then the rest: _prepare)."""
        if self._lowered == 0 and self.mute is not None:
            self._volume(self.mute)
        self._lowered += 1

    def _unmute(self) -> None:
        """Their volume back, at the outermost warm-up's end — only while it
        still reads the warm-up's: one changed since is someone's own."""
        self._lowered -= 1
        if self.mute is None or self._lowered > 0:
            return
        st = self.link("get_state")
        if st is not None and abs(st["volume"] - self.mute) <= _DB_EPS:
            self._volume(self.volume)

    def _volume(self, value: float) -> None:
        link = self.link
        link("set_volume", value)
        st = link("get_state")
        if st is None or abs(st["volume"] - value) > _DB_EPS:
            raise Refused("HQPlayer did not take the volume")

    # -- one fragment (§15.1) -----------------------------------------------------------

    def _fragment(self, name: str, anchor: Optional[float], silence_s: Optional[float] = None, *,
                  warm: bool = False, since: Optional[float] = None, label: Optional[str] = None,
                  before: Optional[Tuple[str, "Played"]] = None, learn: bool = False,
                  whole: bool = False) -> Played:
        """Play `name`'s fragment: Play, and Pause at Play's answer — HQPlayer
        carries the Pause out before the source reaches its meter (6.3.3, the
        lab run of 2026-11-23: 32 of 32 in PCM and SDM), so the pause holds at
        the lead's start whatever the meter's reader does (AB-2 F12, §13 Q7);
        resumed, never before the meter's first frame says the build is over,
        so its sound leaves the output `silence_s` after `anchor` (the
        warm-up: at once, a short cut or the `whole` passage), and waited out
        to its end. The lead's mark checks
        that premise after the fact (Q8). A silence that missed is played on
        (AB-3) and its slip taken in (_slip); `before`, the fragment played
        before it in its step, is the end a late landing may have waited
        for. The chain's — its warm-up's too — plays as soon as HQPlayer can
        (the owner's word of 2026-12-08: _unaligned), and so does the passage
        learned in either form (`learn`, AB-5: it plays before any warm-up,
        with nothing beside it to keep a silence equal to)."""
        from playback import hqp_benchmark as bench
        link = self.link
        timing = None if warm else self.timings.get(name) if learn else self.timings[name]
        began = time.monotonic() if since is None else since
        self._set(name)
        with self._cv:
            self._reads = []
        lead = self.lead_s
        link("playlist_add", self.warm_cut if warm and not whole else self.cut, clear=True)
        played_at = time.monotonic()
        if self.form == "chain" or learn:
            return self._unaligned(name, timing, anchor, label, began, played_at, warm=warm,
                                   kept=self.form == "chain")
        if not link("play"):
            raise Refused(f"HQPlayer did not play the passage ({link.refusal()})")
        try:
            pausing = link("pause")
        except bench._Silent:
            # the Pause waits FIRST_FRAME_S for the build's end: silent past it
            if timing is not None:
                raise
            self._not_started(name, played_at)
        if not pausing:
            raise Refused(f"HQPlayer refused to pause the passage ({link.refusal()})")
        paused = time.monotonic()
        first = self._first(name, played_at, timing is None, asked=True)
        # Ready to resume: the pause answered (a build may hold its answer)
        # and the build over, whichever came last
        start = max(paused, first) - began
        late = False
        if warm:
            resume = time.monotonic()
        else:
            resume = anchor + silence_s - (lead + timing.r)
            late = began + start > resume
            if late:
                # Ready only after its resume was due: resumed at once, its
                # silence longer by the lateness (noted once it is resumed)
                resume = began + start
            seen = self._sleep_until(resume, silence_s)
            if seen is not None:
                # the source moved while it should be held: stopped now, not
                # heard through the silence (review round 2, M1)
                self._not_held(name, seen, warm, anchor, resume, silence_s)
        resumed = time.monotonic()
        link("play")
        if not warm and late:
            self._slip(name, "late", start=start, before=before)
        # A pause held before the source shows nothing but HQPlayer's zeros
        # before the resume: a marked frame there is one that took hold inside
        # the lead, a sounding one in the music (§13 Q8)
        before = self._source_before(resumed)
        if before is not None:
            self._not_held(name, before, warm, anchor, resume, silence_s)
        self._held = True
        fragment = {"anchor": anchor, "resume": resume, "out_onset": None, "silence_s": silence_s, "slipped": late}

        def heard(out_onset: float) -> None:
            if fragment["out_onset"] is None:
                self.fragments.append(fragment)
            fragment["out_onset"] = out_onset
            self._sounds(label, out_onset)
        onset, last, ended, t = self._play_out(
            name, timing, lambda over: self._onset(resumed), None if warm else heard)
        out_onset, end_out = onset + t.d, last + t.d
        t = replace(t, start=start, r=out_onset - resumed - lead)
        if warm:
            return Played(out_onset, end_out, ended, t)
        self._mend(name, t)
        gap = out_onset - anchor
        fragment.update(out_onset=out_onset, slipped=late or abs(gap - silence_s) > self.tolerance)
        if fragment["slipped"] and not late:    # a late one's silence is long by its lateness, not a second slip
            self._slip(name, "check", r=t.r)
        return Played(out_onset, end_out, ended, t, gap=gap, slipped=fragment["slipped"])

    def _unaligned(self, name: str, timing: Optional[search.Timing], anchor: Optional[float],
                   label: Optional[str], began: float, played_at: float, *, warm: bool,
                   kept: bool = True) -> Played:
        """A fragment of the chain (the owner, 2026-12-08), or its warm-up's
        play (`timing` None): no silence to meet, so no pause and no lead —
        Play, HQPlayer's own zeros before the source, the passage from its
        first sample (the 20 ms fade-in). Its silence is its own need, from
        `anchor` (the sound before it out, or the tap): the filter set and
        the cut added, the build, Play's start, HQPlayer's zeros, its output
        delay — measured, never a slip; nothing a pause could miss. A pause
        resumed at once would need the lead back (it holds only in a lead:
        held in the music it starts the passage late), and the lead costs
        more than the zeros the pause skips. A play with no `timing` yet —
        the warm-up's, or the passage learned before one — measures the
        filter's start (the cap), output delay and rate. With no lead the
        first frame of its sound is no onset (_paced)."""
        link = self.link
        self.sounding = None if warm else {"which": None}
        self._publish()
        if not link("play"):
            raise Refused(f"HQPlayer did not play the passage ({link.refusal()})")
        first = self._first(name, played_at, timing is None)
        fragment = {"anchor": anchor, "resume": None, "out_onset": None, "silence_s": None, "slipped": False}
        gaps, longest = list(self.gaps), self.longest or 0.0

        def noted(out_onset: float) -> None:
            fragment["out_onset"] = out_onset
            if kept:
                # the pair's learn play (`kept` False) is no silence of its
                # record: the row's silence_s is the pair's longest P
                gap, was = out_onset - anchor, self.longest
                self.gaps, self.longest = gaps + [round(gap, 2)], max(longest, gap)
                if self.longest != was:
                    self._note_row(silence_s=self.longest)

        def heard(out_onset: float) -> None:
            if fragment["out_onset"] is None:
                self.fragments.append(fragment)
            noted(out_onset)
            self._sounds(label, out_onset)
        onset, last, ended, t = self._play_out(
            name, timing, lambda over: self._paced(played_at, over), None if warm else heard)
        out_onset, end_out = onset + t.d, last + t.d
        t = replace(t, start=max(first - began, 0.0))
        if warm:
            return Played(out_onset, end_out, ended, t)
        noted(out_onset)
        # `r`, a resume's way to the output, is the pair's: no chain play
        # resumes, and a pair's passage learned again keeps its warm-up's
        self._mend(name, replace(t, r=timing.r + t.d - timing.d) if timing is not None and timing.r else t)
        return Played(out_onset, end_out, ended, t, gap=out_onset - anchor)

    def _play_out(self, name: str, timing: Optional[search.Timing], begun: Callable[[bool], Optional[float]],
                  heard: Optional[Callable[[float], None]]) -> Tuple[float, float, float, search.Timing]:
        """`name`'s play from its first frame (its resume) to its end: when
        its sound began on the meter (`begun`, None until the frames say;
        asked with True once the play is over), its last sounding frame's own
        time, when its end showed (_end), and what it says of the filter: its
        output delay and output rate, the tail after its sound. The delay is
        what Status says last of the play: at a start it may say another or
        none (_told), and no field of an answer tells such a figure from the
        filter's own — so Status is asked as the meter reads on (TOLD_S)
        until the sound has left the output, then at every second, and the
        last word stands. `heard` is told when the sound leaves the output:
        by the sitting's figure (`timing`), at the meter's word alone, before
        Status is asked anything; again where the play's own answers differ
        by what a bar can show (SAID_S), unless a whole play heard before
        confirmed the figure (Timing.heard): that bar never moves, for an old
        delay said at every start would tell the filter by its jump. With no
        figure yet, by the first the play gives."""
        from hqplayer_client import PlaybackState
        held = None if timing is None else (timing.d, timing.rate)
        stands = timing is not None and timing.heard
        own = onset = by = None
        deadline = time.monotonic() + SOUND_S + self.lead_s

        def tell(over: bool = False) -> None:
            nonlocal onset, by
            if onset is None:
                with self._cv:
                    onset = begun(over)
                if onset is None and (over or time.monotonic() > deadline):
                    raise Refused("HQPlayer's meter showed no sound of the passage")
            goes = held if stands or own is None else own
            if onset is not None and goes is not None and (by is None or abs(goes[0] - by) > SAID_S):
                by = goes[0]
                if heard is not None:
                    heard(onset + by)

        def told(status) -> bool:
            nonlocal own
            own = self._told(status, name) or own
            tell()
            return ((status is None or status.state != PlaybackState.STOPPED)
                    and (by is None or time.monotonic() < onset + by))
        if held is not None:
            onset = self._wait(lambda: begun(False), SOUND_S + self.lead_s, "sound of the passage")
            tell()
        last, ended = self._end(told=told)
        tell(over=True)
        self.sounding = None
        if own is None and held is None:
            if heard is None:
                raise _WarmLate("untold")
            raise Refused(NO_DELAY)
        d, rate = own or held
        return onset, last, ended, search.Timing(d=d, start=0.0, r=0.0, tail=max(ended - last - d, 0.0), rate=rate,
                                                 heard=heard is not None and own is not None)

    def _told(self, status, name: str) -> Optional[Tuple[float, int]]:
        """What a Status answer says of `name`'s play: its output delay and
        output rate, or None. Over a stream begun anew HQPlayer says a delay
        of 0 until it has the filter's; over one still running it names the
        new filter and its rate at once and, beside them, the delay of the
        filter before, for up to 0.8 s (docs/HQPLAYER_INTEGRATION.md).
        HQPlayer 5 says none at all."""
        from hqplayer_client import PlaybackState
        if (status is None or status.state == PlaybackState.STOPPED or status.active_filter != name
                or not status.output_delay or not status.active_rate):
            return None
        return status.output_delay, status.active_rate

    def _mend(self, name: str, seen: search.Timing) -> None:
        """What a play heard to its end says of its filter, `seen`: where its
        output delay or rate is not the sitting's (a warm-up is a second
        long, and Status may lag through all of it), what was reckoned from
        that one is `seen` now, for every play after it; the figure it leaves
        is one a whole play stands behind either way."""
        old = self.timings.get(name)
        if old is None or not seen.heard:
            return
        if abs(old.d - seen.d) > SAID_S or old.rate != seen.rate:
            old = replace(old, d=seen.d, r=seen.r, tail=seen.tail, rate=seen.rate)
        self.timings[name] = replace(old, heard=True)

    def _not_held(self, name: str, cause: str, warm: bool, anchor: Optional[float],
                  resume: float, silence_s: Optional[float]) -> None:
        """The pause took hold inside the lead or the music, not before the
        source (§13 Q8): the warm-up plays it again; a fragment heard is
        stopped at once — one held in the lead never reaches its music — and
        ends the sitting (AB-3): its timing cannot be kept. The answers given
        stand."""
        self._stop_out()
        if warm:
            self._record_slip(name, cause, warm=True)
            raise _WarmLate(cause)
        if cause == "music":
            self.fragments.append({"anchor": anchor, "resume": resume, "out_onset": None,
                                   "silence_s": silence_s, "slipped": True})
        self._record_slip(name, cause, warm=False)
        self.slipped += 1
        self._note_row(slipped=self.slipped)
        raise Refused(HELD_THEN_NOT if self._answers else NEVER_HOLDS)

    def _stop_out(self) -> None:
        self.link("stop")
        self._end()
        self.sounding = None

    def _slip(self, name: str, cause: str, *, start: float = 0.0, r: Optional[float] = None,
              before: Optional[Tuple[str, "Played"]] = None) -> None:
        """A silence missed and played on (AB-3), `cause` what read it (§13
        Q9: recorded, so a sitting tells whether the reader's lag makes slips
        at all), and what was seen taken in by the filter (AB-2 §2.3, never a
        sitting-wide P) for the steps after — 'late', the resume due before
        the pause answered or the build was over: its start grows to what it
        took, by a slip's step (`grown`), and the tail of the fragment before
        it in the step to what that one's end took; 'check', its sound out
        early or late: the resume's way there `r` replaced. No filter's need
        ever shrinks within a sitting."""
        old = self.timings[name]
        late = cause == "late"
        self.timings[name] = replace(
            old, start=max(old.start, start), r=old.r if r is None else r,
            grown=old.grown + (SLIP_STEP_S if late else 0.0))
        if late and before is not None and before[0] in self.timings:
            prev, played = before
            was = self.timings[prev]
            self.timings[prev] = replace(was, tail=max(was.tail, played.timing.tail))
        self.slipped += 1
        self._record_slip(name, cause, warm=False)
        self._note_row(slipped=self.slipped)

    def _record_slip(self, name: str, cause: str, *, warm: bool) -> None:
        if self.row is None:
            return
        self._slip_n += 1
        db_execute("""
            INSERT INTO hqp_ab_slips (sitting_id, n, filter, cause, warm)
            VALUES (%(s)s, %(n)s, %(f)s, %(c)s::hqp_ab_slip_cause, %(w)s)
        """, {"s": self.row, "n": self._slip_n, "f": name, "c": cause, "w": warm})

    def _set(self, name: str) -> None:
        """The context's slot to `name` (§14.5), the other as they had it; a
        slot found changed from what the sitting set is someone else's
        change."""
        link = self.link
        st = link("get_state")
        if st is None:
            raise Refused("HQPlayer did not report its state")
        # Before its first set (the sheet waits on the passage and the form,
        # AB-5) the slots are as the sitting read them at its open
        held = self._slots(self.set_now) if self.set_now is not None else (self.before_nx, self.before_x1)
        if (st["filterNx"], st["filter1x"]) != held:
            raise _Left("a DSP change came from elsewhere")
        nx, x1 = self._slots(name)
        if (st["filterNx"], st["filter1x"]) != (nx, x1):
            # On the row before it is sent, as in memory for the put-back: a
            # sitting that dies with the send carried out and no word of it
            # owes that filter's removal (recover) — whichever set it was,
            # the first of a sitting among them (a candidate's speed play)
            self.sending = name
            self._note_row(sending=name)
            if not link("set_filter", nx, x1 if x1 is not None and x1 >= 0 else None):
                # answered with an error: the slot is as it was, and that
                # filter set in HQPlayer's window later is the person's
                said = link.refusal()
                self.sending = None
                self._note_row(sending=None)
                raise _FilterRefused(name, said)
        self.set_now, self.sending = name, None
        self._note_row(last_set=name, sending=None)

    def _set_rate(self, index: int) -> None:
        """The output rate chosen for a stopped HQPlayer at Auto (AB-4): its
        row says what to put back before it is sent (a crash or a lost answer
        after the send leaves it owed), then set and read back."""
        link = self.link
        self._note_row(set_rate=index, before_rate=self.before_rate)
        if not link("set_rate", index):
            raise Refused(f"HQPlayer refused the output rate ({link.refusal()})")
        st = link("get_state")
        if st is None or st["rate"] != index:
            raise Refused("HQPlayer did not take the output rate")

    def _slots(self, name: str) -> Tuple[int, int]:
        i = self.index[name]
        return (self.before_nx, i) if self.ctx["slot"] == "1x" else (i, self.before_x1)

    def _end(self, theirs: bool = False,
             told: Optional[Callable[[Any], bool]] = None) -> Tuple[float, float]:
        """The fragment's end: its last sounding frame's own time, and when
        the end showed — the meter quiet for QUIET_S and Status stopped.
        Status is read at every second of the wait as well: an entry that is
        not the sitting's playing is another controller's. `told` hears each
        answer, and while it says so the next is asked for at the meter's
        first read TOLD_S after it. A Stop once the last sound has left the
        output ends it no sooner (AB-3's lab evening: the end shows ~1.9 s
        after the sound left either way)."""
        from hqplayer_client import PlaybackState
        deadline = time.monotonic() + END_S
        # What the person heard sends frames through its tail: before the
        # tap's session opened, no read is the meter not there yet, not quiet
        heard = theirs and self.was_playing
        due = 0.0 if told is not None else None
        while True:
            quiet = self._quiet(1.0, heard=heard, due=due)
            status = self.link("get_status")
            if quiet and status is not None and status.state == PlaybackState.STOPPED:
                with self._cv:
                    last = self._last_sound()
                return (last if last is not None else time.monotonic()), time.monotonic()
            if (not theirs and status is not None and status.state != PlaybackState.STOPPED
                    and status.uri and not any(t in status.uri for t in self._tokens)):
                raise _Left(TAKEN, taken=True)
            if told is not None:
                due = time.monotonic() + TOLD_S if told(status) else None
            if time.monotonic() > deadline:
                raise Refused("HQPlayer did not finish the passage")
            if quiet:
                self._pause(STATUS_TICK_S)

    def _quiet(self, most: float, heard: bool = False, due: Optional[float] = None) -> bool:
        """Whether the meter has been quiet for QUIET_S, waited for at most
        `most` seconds, or until it reads again at `due` or after — `heard`:
        with no read yet, counted from the tap's session's open (a tail over
        before it connected sends nothing), and not before it opened."""
        until = time.monotonic() + most
        opened = self._session_opened() if heard else 0.0
        with self._cv:
            while True:
                if self._stopping:
                    raise _Stopped()
                if not self._reads and opened is None:
                    if time.monotonic() >= until:
                        return False
                    self._cv.wait(until - time.monotonic())
                    continue
                last_read = self._reads[-1][0] if self._reads else opened
                quiet_at = last_read + QUIET_S
                now = time.monotonic()
                if now >= quiet_at:
                    return True
                if now >= until or (due is not None and last_read >= due):
                    return False
                self._cv.wait(min(quiet_at, until) - now)

    # -- the meter's reads ----------------------------------------------------------------

    def _session_opened(self) -> Optional[float]:
        """When the meter's connection opened since the tap, or None."""
        return next((x["open"] for x in reversed(hqp_meter.meter.seen()["sessions"])
                     if x["open"] >= self.tapped_at), None)

    def _first_frame(self, after: float) -> Optional[float]:
        return next((at for at, _, _ in self._reads if at > after), None)

    def _source_before(self, t: float) -> Optional[str]:
        """What of the source the meter showed in the reads that arrived by
        `t`: 'music' (a sounding frame), 'mark' (the lead's), or None — all
        HQPlayer's zeros. Read when the resume goes out, so the passage's own
        digital silence after the lead is never taken for a pause; a reader
        starved through the landing reads such frames after it, and the
        check of the silence is what then sees a pause held late."""
        with self._cv:
            levels = [lv for at, _, read in self._reads if at <= t for lv in read]
        if any(lv > MARK_MAX for lv in levels):
            return "music"
        return "mark" if any(lv > 0.0 for lv in levels) else None

    def _onset(self, after: float) -> Optional[float]:
        """The first sounding frame's own time: its read's arrival less the
        hops after it in the read — read-local (§13 Q9 (a): a reader that
        came to it late reads it late, a check long; BACKLOG B-140)."""
        for at, hop, levels in self._reads:
            if at > after:
                for k, lv in enumerate(levels):
                    if lv > MARK_MAX:
                        return at - (len(levels) - 1 - k) * hop
        return None

    def _paced(self, after: float, over: bool = False) -> Optional[float]:
        """The first sound of a play begun with no lead, at the pace the
        output plays: the earliest its frames agree on over PACE_S of them
        (over fewer where the play is `over`), each its own time (_onset)
        less its place after the first — None until they are there. A first
        frame's own time is not that at a start: HQPlayer, filling its
        buffers, sends the first of the source at once, so it is late by
        0.27–0.39 s (each of the 92 such plays of the lab's records of
        2026-11-17 and 2026-12-08, PCM and SDM). A resume's is not: the pair's lead
        plays that stretch out before its music."""
        first, k = None, 0
        for at, hop, levels in self._reads:
            if at <= after:
                continue
            for i, lv in enumerate(levels):
                if first is None and lv <= MARK_MAX:
                    continue
                own = at - (len(levels) - 1 - i) * hop - k * hop
                first = own if first is None else min(first, own)
                k += 1
                if k * hop >= PACE_S:
                    return first
        return first if over else None

    def _last_sound(self) -> Optional[float]:
        for at, hop, levels in reversed(self._reads):
            for k in range(len(levels) - 1, -1, -1):
                if levels[k] > MARK_MAX:
                    return at - (len(levels) - 1 - k) * hop
        return None

    def _wait(self, pred: Callable[[], Optional[float]], limit: float, what: str) -> float:
        deadline = time.monotonic() + limit
        with self._cv:
            while True:
                if self._stopping:
                    raise _Stopped()
                got = pred()
                if got is not None:
                    return got
                left = deadline - time.monotonic()
                if left <= 0:
                    raise Refused(f"HQPlayer's meter showed no {what}")
                self._cv.wait(left)

    def _sleep_until(self, t: float, silence_s: float) -> Optional[str]:
        """The silence: the one timed wait, ended by the resume — or by a
        frame of the source the meter shows meanwhile (a pause that did not
        hold, §13 Q8): its cause, at once."""
        self.sounding = {"which": None, "silence_s": round(silence_s, 2)}
        self._publish()
        with self._cv:
            while (left := t - time.monotonic()) > 0:
                if self._stopping:
                    raise _Stopped()
                seen = self._source_before(time.monotonic())
                if seen is not None:
                    return seen
                self._cv.wait(left)
            if self._stopping:
                raise _Stopped()
        return None

    def _pause(self, seconds: float) -> None:
        with self._cv:
            if self._stopping:
                raise _Stopped()
            self._cv.wait(seconds)
            if self._stopping:
                raise _Stopped()

    # -- learning the passage, the test -------------------------------------------------------

    def _learn(self) -> None:
        """▶ Play: the passage with their own filter, in either form — to find
        the passage and warm up the ear (the owner, 2026-12-09, AB-4 item 8:
        the pair's A and B belong to its test) — no duel, no listen, a count
        on the sitting. It may be the sitting's first play (AB-5): the rate
        it plays at is read off it (_played_at)."""
        self.phase = "learning"
        self.gaps, self.silence_s = [], None
        self._publish()
        # a failure is the sitting's end: its screen stays until it has ended
        played = self._fragment(self.yours, time.monotonic(), label="yours", learn=True)
        self.phase = "ready"
        self.learned += 1
        self.learn_total += 1
        self._note_row(learn_plays=self.learn_total)
        self._played_at(played.timing.rate)

    def _step(self, plays: List[str], anchor: float, labels: List[str], ref: Optional[str] = None,
              floor: Optional[float] = None) -> Tuple[Optional[float], List[Played]]:
        """One step's fragments in order, each after the one before. The
        pair: each the step's P after it (AB-2: P per step, from the filters
        it plays and `ref`, the side a one-fragment replay is compared with),
        never under `floor` (a replay: its step's P); a silence that missed
        is played on. The chain (the owner, 2026-12-08): each as soon as
        HQPlayer can, its own silence heard and kept (`gaps`), no P.
        Returns the P it was played at (None: the chain) and what each
        fragment played."""
        self.gaps = []
        if self.form == "chain":
            p = None
        else:
            p = search.silence([self.timings[n] for n in plays], self.lead_s,
                               self.timings.get(ref) if ref is not None else None)
            p = max(p, floor or 0.0)
            self.longest = max(self.longest or 0.0, p)
            self._note_row(silence_s=self.longest)
        self.silence_s = p
        self._publish()
        at, before, out = anchor, None, []
        for name, label in zip(plays, labels):
            played = self._fragment(name, at, p, label=label, before=before)
            out.append(played)
            at, before = played.end_out, (name, played)
        return p, out

    def _answered(self, plays: List[str], labels: List[str],
                  p: Optional[float]) -> Tuple[Dict[str, Any], List[int], bool]:
        """The step's answer, and its replays played meanwhile (AB-3 Q8–Q10):
        either side or both again — the pair's at the step's P at least, the
        chain's as soon as HQPlayer can — from the tap
        (nothing plays when one is taken). An answer tapped during one is
        taken once it is over. Returns the answer's args, the replays of
        each side, and whether a replay's silence missed."""
        replays, missed = [0, 0], False
        self.heard_out = None
        self._open("answer")
        self.step_view.update(answerable=True, replay=True)
        self._publish()
        while True:
            name, args = self._take(("answer", "replay"))
            if name == "answer":
                self.step_view.update(answerable=False, replay=False)
                return args, replays, missed
            sides = {"first": (0,), "second": (1,), "both": (0, 1)}[args["side"]]
            for i in sides:
                replays[i] += 1
            self.step_view["replay"] = False
            try:
                _, played = self._step([plays[i] for i in sides], time.monotonic(),
                                       [labels[i] for i in sides],
                                       ref=plays[1 - sides[0]] if len(sides) == 1 else None, floor=p)
                missed = missed or any(x.slipped for x in played)
                self.heard_out = played[-1].end_out
            finally:
                with self._cv:
                    self._replaying = False
                    self.step_view["replay"] = self._open_for == "answer"
                self._publish()

    def _ahead(self, chain: search.Chain) -> bool:
        """Q15: before the next step, every filter the answers can reach next
        (AHEAD steps of the tree from where they left it) warmed — between
        two steps, never inside one, where nothing heard needs remembering.
        True when it warmed one."""
        warmed = False
        while chain.ended is None and chain.steps_left > 0:
            names = [n for n in search.pool(chain.search, steps=min(search.AHEAD, chain.steps_left))
                     if n not in self.timings]
            if not names:
                break
            self._warm(names)
            warmed = True
        return warmed

    def _test_chain(self) -> Tuple[str, Optional[str]]:
        """Blind (AB-5): each step plays the one to beat and the probe as A
        and B in the chain's drawn order; nothing is said on a pick, and
        HQPlayer's slot is never left on one — the result offers the winner
        (adopt)."""
        chain = self.chain = search.Chain(self.search, self.champion)
        self.phase = "testing"
        anchor = time.monotonic()
        while True:
            if self._ahead(chain):
                anchor = time.monotonic()
            step = chain.step()
            if step is None:
                if chain.ended == "done" and self._chain_end(chain):
                    self.phase = "testing"
                    anchor = time.monotonic()
                    continue
                break
            # Counted as played, a check like any other and no total beside
            # it: a number that stood still, or a total that grew, would say
            # the last answer was for the one to beat (AB-5)
            self._steps += 1
            self.step_view = {"n": self._steps, "answerable": False, "replay": False,
                              "labels": list(SIDES)}
            self._publish()
            p, played = self._step(step.plays, anchor, SIDES)
            args, replays, _ = self._answered(step.plays, SIDES, p)
            # the next silence from the tap, or from a replay heard after it
            anchor = max(args["at"], self.heard_out or 0.0)
            duel = chain.answer(chain.outcome(args["answer"]))
            self._duel(duel, p, replays, played)
            if duel.check and not duel.counted:
                self._disqualify(chain)
                self.result = {**self._chain_result(chain), "break": True}
                self.phase = "break"
                return "break", None
        self.result = self._chain_result(chain)
        self.phase = "result"
        return ("done" if chain.ended == "done" else "stopped"), None

    def _chain_end(self, chain: search.Chain) -> bool:
        """The chain's end with every axis closed and filters still unheard:
        "Keep listening" is asked before its result (the design session,
        2026-12-09). True when he keeps listening."""
        if not chain.can_more():
            return False
        trial = chain.search.copy()
        trial.reopen()
        self.step_view = None
        self.end_view = {"more": True, "unheard": len(trial.reachable())}
        self.phase = "end"
        self._open("end")
        self._publish()
        _, args = self._take(("end",))
        self.end_view = None
        return bool(args.get("more")) and chain.more()

    def _test_pair(self) -> Tuple[str, Optional[str]]:
        pair = self.pair = search.Pair(self.yours, self.second)
        self.phase = "testing"
        anchor = time.monotonic()
        while True:
            order = pair.order()
            if order is None:
                break
            self.step_view = {"kind": "round", "n": len(pair.duels) + 1, "of": search.PAIR_CAP,
                              "answerable": False, "replay": False, "labels": list(SIDES)}
            self._publish()
            p, played = self._step(list(order), anchor, SIDES)
            args, replays, missed = self._answered(list(order), SIDES, p)
            anchor = time.monotonic()
            # A round whose pauses came out uneven, in its play or a replay,
            # is kept uncounted (Q12): it is heard again
            uneven = missed or any(x.slipped for x in played)
            answer = {"a": "first", "b": "second", "same": "same"}[args["answer"]]
            self._duel(pair.answer(answer, counted=not uneven), p, replays, played)
            self.say = {"line": UNEVEN} if uneven else None
        # the result counts the uncounted rounds (A3-8); the line said of the last is over
        self.say = None
        self.result = self._pair_result(pair)
        self.phase = "result"
        self._note_row(picked=pair.winner())
        return "done", None

    # -- put back ------------------------------------------------------------------------

    def _put_back(self) -> bool:
        """Their filter in its slot — the chain's too, whatever was answered
        (AB-5: a winner is theirs only by their tap at the end, adopt) — and
        their volume, stopped first. Only over the sitting's own marks
        (§2.4): another controller playing, or slots it did not set, raise
        _Left and nothing is sent; the volume only while it reads the
        warm-up's. Run again when the connection was replaced under it (a
        Stop drops the read it woke). False when HQPlayer did not take it:
        the row owes it (recover)."""
        from hqplayer_client import PlaybackState
        from playback.hqp_benchmark import _again, _Lost
        link = self.link
        if not self._tokens and self.set_rate is None:
            return True         # ended before its first Stop: it changed nothing to put back
        want = self.yours
        nx, x1 = self._slots(want)
        # Slots the sitting set: the filter it set last, or the one it was
        # setting (a SetFilter whose answer was lost) — whatever phase it was
        # in — or the person's own before it. Any other is a change made in
        # HQPlayer's window, a warmed candidate included.
        own = {(self.before_nx, self.before_x1), (nx, x1)} | {
            self._slots(n) for n in (self.set_now, self.sending) if n is not None}

        def once() -> bool:
            st, status = link("get_state"), link("get_status")
            if st is None or status is None:
                return False
            if (status.state != PlaybackState.STOPPED and status.uri
                    and not any(t in status.uri for t in self._tokens)):
                raise _Left(TAKEN, taken=True)
            if (st["filterNx"], st["filter1x"]) not in own:
                raise _Left("a DSP change came from elsewhere")
            link("stop")
            lowered = self.mute is not None and abs(st["volume"] - self.mute) <= _DB_EPS
            if lowered:
                link("set_volume", self.volume)
            # the rate it chose at Auto, still the one it set (AB-4)
            if self.set_rate is not None and st["rate"] == self.set_rate:
                link("set_rate", self.before_rate)
            if (st["filterNx"], st["filter1x"]) != (nx, x1):
                link("set_filter", nx, x1 if x1 is not None and x1 >= 0 else None)
            st = link("get_state")
            if st is None:
                return False
            self.refused = _refusal(st, (nx, x1), want, self.volume if lowered else None, self.set_rate)
            return self.refused is None
        try:
            return _again(once)
        except (_Lost, OSError) as e:
            logger.warning("Comparison: HQPlayer not put back yet (%s) — at its next answer", e)
            return False

    # -- the record ------------------------------------------------------------------------

    def _open_row(self) -> None:
        self.row = db_query_one("""
            INSERT INTO hqp_ab_sittings
                   (hqp_endpoint_id, engine, mode, slot, fractional, form, track_id, from_s,
                    length_s, tolerance_s, before_filter_nx, before_filter_1x, before_volume,
                    muted_to, champion)
            VALUES (%(e)s, %(g)s, %(m)s, %(s)s, %(f)s, %(form)s, %(t)s, %(from)s, %(len)s, %(tol)s,
                    %(bnx)s, %(b1x)s, %(vol)s, %(mute)s, %(champ)s)
            RETURNING id
        """, {"e": self.ep["id"], "g": self.engine, "m": self.ctx["mode"], "s": self.ctx["slot"],
              "f": self.ctx["fractional"], "form": self.form, "t": self.track["track_id"],
              "from": self.from_s, "len": self.length_s, "tol": self.tolerance,
              "bnx": self.before["nx"], "b1x": self.before["1x"], "vol": self.volume,
              "mute": self.mute, "champ": self.yours})["id"]

    _COLUMNS = {"form": "%s::hqp_ab_form", "fractional": "%s", "from_s": "%s", "length_s": "%s", "lead_s": "%s",
                "silence_s": "%s", "slipped": "%s", "learn_plays": "%s", "champion": "%s",
                "picked": "%s", "last_set": "%s", "sending": "%s", "fresh": "%s", "set_rate": "%s",
                "before_rate": "%s", "left_on": "%s"}

    def _note_row(self, **cols) -> None:
        if self.row is None:
            return
        sets = ", ".join(f"{k} = {self._COLUMNS[k] % ('%(' + k + ')s')}" for k in cols)
        db_execute(f"UPDATE hqp_ab_sittings SET {sets} WHERE id = %(id)s", {**cols, "id": self.row})

    def _close_row(self, ended: str, put: bool, own: Optional[str] = None) -> None:
        """`own` how the sitting itself ended, when its put-back then found
        HQPlayer left to someone (`ended` left): its pick stands."""
        if self.row is None:
            return
        own = own or ended
        picked = None
        shown = own in ("done", "stopped") or (own == "failed" and self.result is not None)
        if self.chain is not None and shown and self.chain.duels:
            # what the answers preferred — their own where "no difference"
            # alone changed the one to beat; whether they then made it theirs
            # is a DSP change of its own (adopt)
            picked = self.chain.start if self.chain.only_same() else self.chain.champion
        elif self.pair is not None and own == "done":
            picked = self.pair.winner()
        # Not put back: the row owes it (recover) — the answers stand
        db_execute("""
            UPDATE hqp_ab_sittings
               SET ended_at = now(), ended = %(ended)s::hqp_ab_end, owed = NOT %(put)s,
                   picked = coalesce(%(picked)s, picked)
             WHERE id = %(id)s
        """, {"put": put or ended == "left", "ended": ended, "picked": picked, "id": self.row})

    def _duel(self, d: search.Duel, silence_s: Optional[float], replays: Sequence[int],
              played: Sequence[Played]) -> None:
        """`silence_s`: the P its fragments were played at — the duel's (None:
        the chain's, played unaligned);
        `replays` of each side and `played`, its two fragments (the silence
        each was heard after, AB-3), in the order heard — kept by name: the
        chain's row names the one to beat first whatever played first
        (`second_first`, AB-5)."""
        self._answers += 1
        if d.second_first:
            replays, played = replays[::-1], played[::-1]
        db_execute("""
            INSERT INTO hqp_ab_duels (sitting_id, n, first_name, second_name, answer, axis,
                                      check_step, counted, swapped, silence_s, replays_first,
                                      replays_second, gap_first_s, gap_second_s, second_first)
            VALUES (%(s)s, %(n)s, %(a)s, %(b)s, %(ans)s::hqp_ab_answer, %(axis)s::hqp_ab_axis,
                    %(check)s, %(counted)s, %(swapped)s, %(p)s, %(r1)s, %(r2)s, %(g1)s, %(g2)s, %(sf)s)
        """, {"s": self.row, "n": d.n, "a": d.first, "b": d.second, "ans": d.answer,
              "sf": d.second_first,
              "axis": d.axis, "check": d.check, "counted": d.counted, "swapped": d.swapped,
              "p": None if silence_s is None else round(silence_s, 2),
              "r1": replays[0], "r2": replays[1],
              "g1": round(played[0].gap, 2), "g2": round(played[1].gap, 2)})

    def _disqualify(self, chain: search.Chain) -> None:
        ns = [d.n for d in chain.duels if not d.counted]
        db_execute("UPDATE hqp_ab_duels SET counted = FALSE WHERE sitting_id = %(s)s AND n = ANY(%(ns)s)",
                   {"s": self.row, "ns": ns})

    # -- what the sheet shows ---------------------------------------------------------------

    def _reason_words(self, reason: str, name: str, **kw) -> str:
        f = next((x for x in self.all_filters if x.name == name), None)
        from hqp_atlas import rate_name
        other = next((x.name for x in self.all_filters
                      if f is not None and x.group == f.group and x.name != name
                      and (x.name == self.yours or x in self.screened.candidates)), None)
        if reason == "too_slow" and f is not None and f.speed is None and f.implied_from:
            reason = "too_slow_implied"
        if reason == "not_measured_here" and not self.verifies:
            reason = ("not_measured_no_play" if not self.ctx["fractional"]
                      else "not_measured_fractional" if self.rate_seen else "not_measured_unseen")
        before = self.priors.get(name) if reason in ("heavy_before", "slow_before") else None
        if before is not None and before["heavy"] == "too_heavy":
            reason = "heavy_before_ended"
        if before is not None and before["dropout"]:
            reason = "slow_before_dropout"
        words = WORDS[reason]
        return words.format(here=f"{f.prior_speed:.2f}" if f and f.prior_speed else "?",
                                    at_src=rate_name(before["src"] or self.ctx["src_rate"]) if before else "",
                                    at_out=rate_name(before["out"] or self.ctx["rate_out"]) if before else "",
                                    at_engine=(before["engine"] or self.engine) if before else "",speed=f"{f.speed:.1f}" if f and f.speed else "?",
                                    no_play=self.no_play,
                                    src=rate_name(self.ctx["src_rate"]),
                                    out=rate_name(self.ctx["rate_out"]),
                                    other=other or "another one",
                                    rate=rate_name(kw.get("rate") or self.ctx["rate_out"]),
                                    pause=math.ceil(kw.get("pause") or 0),
                                    said=f" ({kw['said']})" if kw.get("said") else "",
                                    from_rate=rate_name(f.implied_from) if f and f.implied_from else "")

    def _left_out(self, screened: search.Screened) -> List[Dict[str, Any]]:
        """Each filter left out, its reason in words, and whether "Try it"
        may take it back (AB-4): a reason a speed play can answer — offered
        where none can too, its tap then saying why not."""
        pair = screened is self.second_list
        by_name = {f.name: f for f in self.all_filters}

        def joins(n: str) -> bool:
            # its speed aside, what the list asks of it: the rate, the atlas
            # (the chain) — never a play for one that could not join
            f = by_name.get(n)
            return f is not None and f.reaches and (pair or self.atlas is None or f.at is not None)
        return [{"name": n, "why": self._reason_words(r, n, **self._left_with(n, pair)),
                 "try": r in search.TRYABLE and joins(n)}
                for r, names in list(screened.left_out.items()) for n in list(names)]

    def _chain_view(self) -> Dict[str, Any]:
        """Find my filter on the first screen: what it hears, what it left
        out (with "Try it"), the context's earlier sittings as lines (AB-4:
        they order the search, never close it; "Start again" forgets them)
        — or, before its pool, why it cannot start yet (review round 3)."""
        # read once: the sitting's thread drops both at a re-key
        going = self.__dict__.get("search") if "pool" in self.__dict__ else None
        refused = None if going is not None else self._chain_refusal() or self._pool_refused
        return {"to_hear": min(search.CHAIN_STEPS, len(going.pool if going is not None
                                                       else self.screened.candidates)),
                "left_out": self._left_out(self.screened),
                "history": _history(self.earlier, self.engine),
                "refused": None if refused is None else {"message": str(refused), "way": refused.way}}

    def _prep(self) -> Dict[str, Any]:
        """What Start's warm-up plays for the form chosen, and how long that
        takes here, as a range (AB-5): `measured` filters have their speed
        read first (no mark of this build at the track's key), `plays`
        their timing."""
        pool = self.__dict__.get("pool")
        others = (list(pool) if self.form == "chain" and pool is not None
                  else [self.second] if self.form == "pair" and self.second is not None else [])
        names = [self.yours, *others]
        measured = sum(1 for n in names if self._needs_speed(n))
        plays = sum(1 for n in names if n not in self.timings)
        # Before his filter's first play the rate is the rate slot's: at the
        # one HQPlayer plays, every filter may owe its speed play
        can = self.mute is not None and self.no_play in (None, NO_PLAY["fractional"])
        may = measured if self.rate_seen or not can else sum(
            1 for n in names if n not in self._speed_read)
        return {"measured": measured, "may_measure": may, "plays": plays,
                "lo_s": round(measured * self.speed_play_s[0] + plays * TIMING_PLAY_S[0]),
                "hi_s": round(may * self.speed_play_s[1] + plays * TIMING_PLAY_S[1])}

    def _left_with(self, name: str, pair: bool) -> Dict[str, Any]:
        """What a filter's reason names: the rate it played at, the pause
        it left with — the pair's list's, the pair's when it passed there."""
        pauses = self.left_pauses
        return {"rate": self.left_rates.get(name), "said": self.left_said.get(name),
                "pause": (pair and pauses["pair"].get(name)) or pauses["chain"].get(name)}

    def view(self) -> Dict[str, Any]:
        """The sheet's state (GET /api/hqplayer/ab), read whole at every
        change the player status announces (its hold's `seq`)."""
        speeds = {f.name: f.speed for f in self.all_filters}
        out: Dict[str, Any] = {
            "phase": self.phase, "seq": self.seq, "key": self.key, "form": self.form,
            "track": {k: self.track[k] for k in ("title", "artist", "length")},
            "passage": {"from_s": round(self.from_s, 3), "length_s": self.length_s,
                        "was_s": round(self.was_at, 3)},
            "context": {**self.ctx, "words": context_words(self.ctx)},
            "silence_s": None if self.silence_s is None else round(self.silence_s, 2),
            "long_silence": self._long_silence(),
            # Their filter over the cap: kept, and its pauses said long (B-131)
            "own_slow": self._own_slow(),
            # Their filter's own silence over SILENCE_MAX_S: kept, and said up front (AB-3 § 0.19)
            "own_long": self._own_long(),
            "sdm": self.ctx["mode"] == "sdm",
            "warm": {"done": self.warmed[0], "of": self.warmed[1]},
            # Filters warmed between two steps of the test (Q15): its screen stays
            "ahead": self.ahead,
            # The speed plays under way (A3-10): done, of
            "measuring": self.measuring,
            "building": self.building,
            # Start's warm-up, not a "Try it"'s: the test follows it
            "preparing": self._preparing,
            "learned": self.learned, "slipped": self.slipped,
            "lengths": {"min_s": LENGTH_MIN_S, "max_s": min(LENGTH_MAX_S, self.track["length"]),
                        "default_s": LENGTH_DEFAULT_S},
            "yours": {"name": self.yours, "speed": speeds.get(self.yours)},
            "chain": self._chain_view(),
            # The chain's end, asked before its result (AB-4)
            "end": self.end_view,
            # What the warm-up after the choice left out (AB-5), and the rate
            # HQPlayer plays at where its rate slot lists another
            "dropped": self.dropped[:self._said_dropped], "rate_note": self.rate_note,
            # What Start's warm-up plays, and its time as a range
            "prep": self._prep(),
            "second": self.second,
            # `prior`: admitted by a prior, its speed read once chosen (A3-14)
            "seconds": {"list": [{"name": f.name, "speed": f.speed, "tight": f.klass == "tight",
                                  "prior": f.klass is None, "picks": self.picks.get(f.name, 0)}
                                 for f in self.second_list.candidates],
                        "left_out": self._left_out(self.second_list),
                        # None to choose from: why, in place of "one you choose"
                        "empty": (dict(zip(("words", "way"), self._empty(self.second_list)))
                                  if not self.second_list.candidates else None)},
            "picks_yours": self.picks.get(self.yours, 0),
            "step": self.step_view, "say": self.say,
            "result": self.result, "ended": self.ended, "note": self.note,
            # The warm-up's level (B-351: said, a quiet system hears its signal)
            "mute": self.mute is not None, "mute_db": self.mute,
            "fixed": self.vr is None or not self.vr["enabled"],
            # Last: its clock is the moment the view is made
            **self._sounds_when(),
        }
        return out

    def _long_silence(self) -> bool:
        """W20. In the chain it stays once said: a line that came and went
        with a step's own silences would tell the step with the slow filter
        from the next, and so which of the two is the one to beat (AB-5)."""
        now = bool((self.silence_s and self.silence_s > search.LONG_SILENCE_S)
                   or any(g > search.LONG_SILENCE_S for g in self.gaps))
        if self.form == "chain" and self.phase == "testing":
            if self.sounding is None:       # a play's silence is settled at its end (_play_out)
                self._long_said = self._long_said or now
            return self._long_said or now
        return now

    def _own_long(self) -> Optional[float]:
        t = self.timings.get(self.yours)
        if t is None:
            return None
        pause = self._need(t, t)
        return round(pause) if pause > search.SILENCE_MAX_S else None

    def _own_slow(self) -> Optional[float]:
        t = self.timings.get(self.yours)
        return round(t.start, 1) if t is not None and t.start > search.START_MAX_S else None

    def _chain_result(self, chain: search.Chain, cut: bool = False) -> Dict[str, Any]:
        """What was heard, and the winner offered (AB-5, the owner
        2026-12-10): named with its speed beside theirs, "Make it my filter"
        or "Keep mine" (`make`; adopt) — preferred, or lighter where "no
        difference" alone put it in their filter's place (AB-4 item 4);
        §5.2's cost said here, once."""
        speeds = {f.name: f.speed for f in self.all_filters}
        heard: Dict[str, Dict[str, Any]] = {}
        heard[chain.start] = {"name": chain.start, "tag": "yours", "speed": speeds.get(chain.start)}
        for d in chain.duels:
            if d.check:
                continue
            tag = {"second": "better", "first": "worse", "same": "same"}[d.answer]
            heard.setdefault(d.second, {"name": d.second, "speed": speeds.get(d.second)}).update(
                tag=tag, differed=d.axis)
        winner = chain.winner()
        lighter = chain.only_same()
        # the last one preferred to the one to beat: the winner itself, or
        # one "no difference" then gave way to a lighter one
        preferred = next((d.second for d in reversed(chain.duels)
                          if d.counted and not d.check and d.answer == "second"), None)
        if winner is not None:
            heard[winner]["tag"] = "picked" if winner == preferred else "lighter"
        # the winner heard beside the one named with it — or only through
        # lighter ones between, each "no difference" from the one before
        came = next((d for d in reversed(chain.duels)
                     if d.counted and not d.check and d.second == winner), None)
        direct = came is not None and came.first == (preferred or chain.start)
        mine, its = speeds.get(chain.start), speeds.get(winner)
        if winner is None:
            head = f"Your filter stays: {chain.start}."
            sub = f"Nothing changed in HQPlayer · {context_words(self.ctx)}"
        else:
            head = ((f"You heard no difference between yours, {chain.start}, and {winner}." if direct
                     else f"You heard no difference at any step from yours, {chain.start}, down to {winner}.")
                    if lighter
                    else f"You preferred {winner}." if winner == preferred
                    else f"You preferred {preferred}, and heard no difference between it and {winner}." if direct
                    else f"You preferred {preferred}, and then heard no difference at any step down to {winner}.")
            sub = ("" if its is None or mine is None
                   else f"{winner} is lighter here: it runs at {its:.1f}×, yours at {mine:.1f}×." if lighter
                   else f"It runs at {its:.1f}× here; yours, {chain.start}, at {mine:.1f}×."
                   if winner == preferred
                   else f"{winner} is the lighter of the two here: it runs at {its:.1f}×, {preferred} at "
                        f"{speeds[preferred]:.1f}×; yours, {chain.start}, at {mine:.1f}×.")
            # §5.2's cost, by the rule that asked mid-sitting before AB-5 (costly)
            if self.search.by_name[winner].klass == "tight":
                sub = (sub + " That is close to what this computer keeps up with.").strip()
            elif chain.costly(winner):
                sub = (sub + " That is under half your filter's speed here.").strip()
        if winner is not None and chain.ended == "stopped":
            head = "So far y" + head[1:]
        return {"form": "chain", "picked": winner, "yours": chain.start, "lighter": lighter,
                "make": winner is not None,
                # Cut short — stopped, or a failed check's break — the default
                # is his own (C4): "Keep mine" first
                "keep_first": lighter or cut or chain.ended != "done",
                "head": head, "sub": sub, "context": context_words(self.ctx),
                "heard": list(heard.values()),
                # left out by a warm-up between two steps: not said before the first
                "dropped": self.dropped[self._said_dropped:]}

    def _pair_result(self, pair: search.Pair) -> Dict[str, Any]:
        speeds = {f.name: f.speed for f in self.all_filters}
        k, m, same = pair.counts()
        verdict = ("No difference heard here." if pair.why == "same"
                   else "A steady pick in this sitting." if pair.steady()
                   else "A leaning, not shown.")                              # W12, W13
        uneven = sum(1 for d in pair.duels if not d.counted)
        return {"form": "pair", "head": (f"You picked {pair.yours} {k} times, {pair.other} {m} "
                                         f"times; no difference {same} times."),   # W11
                "uneven": (f"{uneven} round{'s' if uneven != 1 else ''} not counted: the pauses came "
                           "out uneven." if uneven else None),                        # A3-8
                "verdict": verdict, "winner": pair.winner(),
                "make": pair.winner() == pair.other,
                "rows": [{"name": pair.yours, "picks": k, "speed": speeds.get(pair.yours)},
                         {"name": pair.other, "picks": m, "speed": speeds.get(pair.other)}]}


def _rate_fixed() -> bool:
    """HQPlayer on this machine says its adaptive output rate is off: the
    rate slot's rate is the one that plays. Elsewhere it is not known."""
    import hqp_library
    from playback.hqp_backend import _stream_mode
    return not _stream_mode() and hqp_library.local_engine().adaptive_rate == "not checked"


def _speed_play_s(endpoint_id: int, engine: str, mode: str) -> Tuple[float, float]:
    """The span of a speed play on this HQPlayer build in `mode`: Play until
    its readings settled, the 10th to the 90th percentile of its own marks."""
    row = db_query_one("""
        SELECT percentile_cont(0.1) WITHIN GROUP (ORDER BY init_s + settle_s) AS lo,
               percentile_cont(0.9) WITHIN GROUP (ORDER BY init_s + settle_s) AS hi
          FROM hqp_dsp_samples
         WHERE hqp_endpoint_id = %(e)s AND hqp_engine = %(g)s AND mode = %(m)s
           AND init_s IS NOT NULL AND settle_s IS NOT NULL
    """, {"e": endpoint_id, "g": engine, "m": mode})
    if row is None or row["lo"] is None:
        return SPEED_PLAY_S
    return float(row["lo"]), float(row["hi"])


def _lead(form: str) -> float:
    """The cut's lead before the passage: the pair's pause holds in it; the
    chain, unaligned since 2026-12-08, has none."""
    return 0.0 if form == "chain" else search.LEAD_MIN_S


def _mute_level(vr: Optional[dict], volume: float) -> Optional[float]:
    from playback.hqp_benchmark import mute_level
    return mute_level(vr, volume)


def _path(p: str):
    from pathlib import Path
    return Path(p)


def _track(manager) -> Dict[str, Any]:
    """The queue's current entry as a sitting cuts it: an owned PCM file
    here (Q4) — its path, the image's offset for a CUE slice, its length,
    rate and channels (the speeds the screen reads are by them)."""
    from pathlib import Path
    from config import settings
    here = manager.spot()
    item = manager.queue.item_at(here.slot if here is not None
                                 else manager.latest_status.get("track_index") or 1)
    if item is None:
        raise Refused("Play a track first: comparing plays a passage of it")
    src = item.opener()
    where = {"hqp": "the HQPlayer's own library"}.get(src.get("kind"), "a stream")
    if src.get("kind") != "file" or item.media_file_id is None:
        raise Refused(f"Comparing plays a cut of a file on this computer; this track plays "
                      f"from {where}.")                                             # W17
    row = db_query_one("""
        SELECT file_path, file_format::text AS format, sample_rate, channels,
               duration_seconds, cue_start_seconds, cue_end_seconds
          FROM media_files WHERE id = %(id)s
    """, {"id": item.media_file_id})
    if row is None:
        raise Refused("Comparing plays a cut of a file on this computer; this track's file "
                      "is not in the library now.")
    if row["format"] in ("DSF", "DFF") or not row["sample_rate"]:
        raise Refused("Comparing plays a cut of a PCM file; this track is DSD.")
    path = settings.translate_to_local_path(row["file_path"])
    if not Path(path).is_file():
        raise Refused("Comparing plays a cut of a file on this computer; this track's file "
                      "is not there now.")
    start = float(row["cue_start_seconds"] or 0.0)
    length = float(row["duration_seconds"] or 0.0)
    if not length and row["cue_end_seconds"] is not None:
        length = float(row["cue_end_seconds"]) - start
    if length < LENGTH_MIN_S:
        raise Refused("This track is too short to compare a passage of it")
    return {"track_id": item.track_id, "title": item.title, "artist": item.artist, "path": path,
            "offset": start, "length": length, "rate": int(row["sample_rate"]),
            "channels": row["channels"] or 2}


def _screen(s: Sitting, filters: List[dict], own: str, shaper: str, mode_name: str):
    """Every filter HQPlayer lists as the sitting sees it — its speed here,
    its reach, its atlas facts — screened for the chain and for the pair."""
    from pathlib import Path
    import hqp_atlas
    from config import settings
    from playback import hqp_load
    overlay = settings.hqp_atlas_overlay
    atlas = hqp_atlas.read(hqp_atlas.SHIPPED, Path(overlay) if overlay else None)
    engine = atlas.engine_for(s.engine, "filter") if atlas is not None else None
    if atlas is not None and (engine is None or not atlas.speaks_of(s.engine, "filter")):
        atlas = None
    ctx = hqp_load.context(s.ep, mode=mode_name, state=s.state)
    hr = hqp_load.headroom(ctx, rate_out=s.ctx["rate_out"], filter=own, shaper=shaper,
                           src_rate=s.ctx["src_rate"], src_channels=s.track.get("channels") or 2)
    s.line = hqp_load.thresholds(ctx)
    s.priors = _priors(s, ctx, shaper)
    key, fs_in = atlas_key(s.ctx["slot"], s.ctx["src_rate"])
    out = []
    for f in filters:
        mark = hr["filters"].get(f["name"]) or {}
        asked = (hr.get("refused") or {}).get("filters", {}).get(f["name"])
        at = group = None
        if atlas is not None:
            found = atlas.lookup("filter", f["name"], engine, s.ctx["mode"])
            if found is not None and found.state in ("measured", "pcm-measurement"):
                at = search.axes_of(found.entry["contexts"].get(key), fs_in)
                ident = atlas.identical(found)
                group = ident[0]["id"] if ident else None
        # Nothing is left out on a guess (AB-4, the owner 2026-12-09). This
        # build's own word at the track's key stands: a refusal, a start over
        # the build limit, one that ended HQPlayer. With no mark there, a
        # filter a speed play can read is owed one and the play decides,
        # whatever a prior says; one that never started is ambiguous (an
        # output gone looks alike) and is tried the same way. Where no play
        # can read it, a prior measured as a mark is (a benchmark point or
        # PASSIVE_COVER listens: hqp_load.priors' `measured`) that keeps up
        # admits it (the design session, Q-B)
        tried = asked in (None, "unstarted")
        pr = None if mark or not tried else s.priors.get(f["name"])
        # A start over the build limit, or one that ended HQPlayer, at a key a
        # prior reads keeps it out of what the sitting plays on its own: no
        # speed play of its own is worth a build that big (AB-3, a Pi's
        # memory) — said as that answer at that key, with "Try it" (the
        # design session, 2026-12-09)
        if pr is not None and pr["heavy"]:
            asked, tried, pr = "heavy_before", False, None
        owed = not mark and tried and s.verifies
        # its speed here as the prior predicts it: the twin's by the load's ratio
        here = None if pr is None else pr["speed"] / pr["k"]
        prior = (None if pr is None
                 else "ok" if pr["measured"] and not pr["dropout"] and here >= s.line["ok"] else "slow")
        # where no play can read it, a prior measured as a mark is that does
        # not keep up is said as that, at its key (review round 2)
        if prior == "slow" and pr["measured"] and not s.verifies:
            asked = "slow_before"
        out.append(search.Filter(f["name"], f["index"], mark.get("speed"), mark.get("class"),
                                 # the class's arithmetic alone (no measurement passed): a stop
                                 # HQPlayer was measured making is the rate check's to say
                                 refusal(RateFilter(f["name"], (f.get("parsed") or {}).get("ratio")),
                                         s.ctx["src_rate"], s.ctx["rate_out"], None) is None, group, at,
                                 # of the start, which a speed measured since says nothing of
                                 asked=asked if asked in hqp_load.START_ANSWERS
                                 else None if mark or owed or prior == "ok" else asked,
                                 implied_from=mark.get("implied_from"),
                                 prior_speed=here, prior=prior, owed=owed,
                                 dropout=bool(mark.get("dropout"))))
    s.all_filters = out
    champion = next(f for f in out if f.name == own)
    return (atlas, search.screen(out, champion, atlas=atlas is not None),
            search.seconds(out, champion, atlas=atlas is not None), champion)


def _priors(s: Sitting, ctx: Dict[str, Any], shaper: str) -> Dict[str, Dict[str, Any]]:
    """What a filter with no mark of this build at the track's key is known
    by (hqp_load.priors: the twin's, an earlier build's), and whether a
    speed play can read it before it plays (Q3, Q4, Q17; `s.verifies`): a
    conversion within the rate family, a source the benchmark makes a signal
    for (stereo PCM) or a track long enough to be read on itself (AB-5), and
    a volume the sitting can lower — `s.no_play`,
    why not, said with "Try it". Where one can, the play decides (AB-4);
    where none can, a prior measured as a mark is admits."""
    from playback import hqp_load
    from playback.hqp_benchmark import measurable
    src, channels = s.ctx["src_rate"], s.track.get("channels") or 2
    s.no_play = (NO_PLAY["fractional"] if s.ctx["fractional"]
                 else NO_PLAY["source"] if not measurable(src, channels) and s.track["length"] < SPEED_CUT_S
                 else NO_PLAY["fixed"] if s.mute is None else None)
    s.verifies = s.no_play is None
    return hqp_load.priors(ctx, rate_out=s.ctx["rate_out"], shaper=shaper, src_rate=src,
                           src_channels=channels)


def _earlier(endpoint_id: int, ctx: Dict[str, Any]) -> List[dict]:
    """The context's counted duels of earlier chain sittings, every HQPlayer
    build's, oldest first — since the last "Start again" there (its sitting
    `fresh`): this build's order the search, every build's winners are heard
    first (search.hint), and each sitting is a line of the page's history."""
    return db_query("""
        SELECT s.id AS sitting, s.engine, s.started_at, d.first_name, d.second_name,
               d.answer::text AS answer, d.axis::text AS axis, d.check_step, d.counted,
               coalesce(d.swapped, FALSE) AS swapped
          FROM hqp_ab_duels d JOIN hqp_ab_sittings s ON s.id = d.sitting_id
         WHERE s.hqp_endpoint_id = %(e)s AND s.mode = %(m)s::hqp_ab_mode
           AND s.slot = %(s)s::hqp_ab_slot AND s.fractional = %(f)s AND s.form = 'chain'
           AND d.counted AND d.axis IS NOT NULL AND NOT d.check_step
           AND s.started_at >= coalesce(
               (SELECT max(f.started_at) FROM hqp_ab_sittings f
                 WHERE f.hqp_endpoint_id = %(e)s AND f.mode = %(m)s::hqp_ab_mode
                   AND f.slot = %(s)s::hqp_ab_slot AND f.fractional = %(f)s AND f.fresh), '-infinity')
         ORDER BY s.started_at, d.n
    """, {"e": endpoint_id, "m": ctx["mode"], "s": ctx["slot"], "f": ctx["fractional"]})


# How the page says an earlier answer (AB-4, item 1: the history as a line)
HEARD = {"same": "no difference heard", "second": "you picked the new one",
         "first": "you kept the one before"}
AXIS_WORDS = {"phase": "phase", "cutoff": "where it cuts", "ringing": "how long it rings"}


def _history(earlier: List[dict], engine: str, most: int = 3) -> List[str]:
    """Each earlier sitting as a line, the newest first: "9 Dec: phase — no
    difference heard; …", its HQPlayer build named when another one's."""
    by: Dict[int, List[dict]] = {}
    for d in earlier:
        by.setdefault(d["sitting"], []).append(d)
    lines = []
    for duels in sorted(by.values(), key=lambda ds: ds[0]["started_at"], reverse=True)[:most]:
        at = duels[0]["started_at"].astimezone()
        build = f", HQPlayer {duels[0]['engine']}" if duels[0]["engine"] != engine else ""
        lines.append(f"{at.day} {at:%b}{build}: " + "; ".join(
            f"{AXIS_WORDS[d['axis']]} — {HEARD[d['answer']]}" for d in duels))
    return lines


# -- a sitting cut short ----------------------------------------------------------------

_OWED = "(ended IS NULL OR owed)"


def owed(endpoint_id: int) -> Optional[dict]:
    """The sitting that still owes HQPlayer its put-back, or None: one the
    process died in (never ended), or one whose put-back HQPlayer did not
    take. A sitting going in this process owes nothing yet."""
    if running():
        return None
    return db_query_one(f"""
        SELECT * FROM hqp_ab_sittings
         WHERE hqp_endpoint_id = %(e)s AND {_OWED} ORDER BY started_at DESC LIMIT 1
    """, {"e": endpoint_id})


def recover(endpoint_id: int, link, again: Callable[[], None] = lambda: None) -> None:
    """A sitting cut short left HQPlayer on a candidate, maybe lowered: put
    back on the playback link the next time HQPlayer answers (the attach),
    on a thread of its own so the attach never waits for it — their volume
    where it still reads the warm-up's first, then the champion (the chain)
    or the filter they had (the pair) in the sitting's slot — and the row
    closed (failed, when it never ended). A person's DSP change or switch
    away first leaves it to them (left_by_person). One HQPlayer does not
    answer is tried again at its next attach. What HQPlayer plays is asked
    only where the volume still reads the warm-up's: a speed play's signal
    is stopped before the volume comes back (AB-3); anything else, the
    sitting's own fragment paused included, is left as it plays — it reads
    as no queue's entry (AB-1-DESIGN §17.2)."""
    row = owed(endpoint_id)
    if row is None:
        return
    threading.Thread(target=_recover, args=(row, link, again), daemon=True,
                     name="hqp-ab-recover").start()


def _recover(row: dict, link, again: Callable[[], None]) -> None:
    row_id = row["id"]
    try:
        with link.command(item=link.item("dsp_knob", link.accept("dsp"))):
            # One put-back at a time: read again under the command lock, so
            # one that waited for another's acts on the row as it ended — a
            # row it closed (put back, refused twice, left) gets nothing
            row = db_query_one(f"SELECT * FROM hqp_ab_sittings WHERE id = %(id)s AND {_OWED}",
                               {"id": row_id})
            if row is None:
                return
            with _lock:
                _putting.add(row_id)
            try:
                if not _put_row_back(row, link.client, again):
                    return
            finally:
                with _lock:
                    _putting.discard(row_id)
    except Exception as e:      # the thread's boundary: tried again at HQPlayer's next answer
        logger.warning("Comparison %s not put back yet: %s", row_id, e)
        again()
        return
    logger.info("Comparison %s, cut short, put back", row_id)


def _put_row_back(row: dict, c, again: Callable[[], None]) -> bool:
    """_recover's put-back on the command lock: True once HQPlayer reads as
    put back and the row is closed."""
    st, filters = c.get_state(), c.get_filters()
    if st is None or filters is None:
        again()
        return False
    lowered = (row["muted_to"] is not None and row["before_volume"] is not None
               and abs(st["volume"] - float(row["muted_to"])) <= _DB_EPS)
    if lowered:
        # A speed play cut short leaves the benchmark's 120 s signal playing
        # (AB-3): stopped before the volume comes back, as a run's recovery
        # does — known by the entry Status names, else (a build that names
        # none: HQPlayer 5) by the playlist holding one, as _recover reads it.
        # Playing with no entry named either way (a PlaylistGet unanswered)
        # is stopped too: at the warm-up's level only the sitting played
        from hqplayer_client import PlaybackState
        from playback.hqp_benchmark import _signal_tokens
        status = c.get_status()
        if status is None:
            again()
            return False
        tokens = _signal_tokens()
        uris = [status.uri] if status.uri else [e.get("uri", "") for e in c.get_playlist()]
        if status.state != PlaybackState.STOPPED and (
                not any(uris) or any(t in u for u in uris for t in tokens)):
            c.stop()
        c.set_volume(float(row["before_volume"]))
    # The rate it chose for a stopped HQPlayer at Auto, still the one it set (AB-4)
    if row["set_rate"] is not None and st["rate"] == row["set_rate"]:
        c.set_rate(row["before_rate"])
    index = {f["name"]: f["index"] for f in filters}
    names = {i: n for n, i in index.items()}
    holds = names.get(st["filter1x"] if row["slot"] == "1x" else st["filterNx"])
    want = index.get(row["champion"] if row["form"] == "chain" else
                     (row["before_filter_1x"] if row["slot"] == "1x" else row["before_filter_nx"]))
    # Only over the sitting's own mark: a slot holding something else than
    # what it set last, or was sending when it died (`sending`, on the row
    # before the SetFilter goes out), is the person's since (HQPlayer's
    # window). A row with neither never set the slot: a sitting that died on
    # its first screen (AB-5: it waits there) puts no filter back over a
    # change made meanwhile
    if want is not None and holds is not None and holds in (row["last_set"], row["sending"]):
        nx, x1 = ((st["filterNx"], want) if row["slot"] == "1x" else (want, st["filter1x"]))
        if (st["filterNx"], st["filter1x"]) != (nx, x1):
            c.set_filter(nx, x1 if x1 is not None and x1 >= 0 else None)
    else:
        nx = x1 = None
    # Closed only once HQPlayer reads as put back
    after = c.get_state()
    if after is None:
        again()
        return False
    refused = _refusal(after, (nx, x1) if nx is not None else None, names.get(want),
                       float(row["before_volume"]) if lowered else None, row["set_rate"])
    if refused is not None:
        if _refused_again(row["id"], refused):
            _close_refused(row, refused)
            return False
        logger.warning("Comparison %s not put back yet: HQPlayer did not take it", row["id"])
        again()
        return False
    db_execute(f"""UPDATE hqp_ab_sittings
                    SET ended = coalesce(ended, 'failed'), ended_at = coalesce(ended_at, now()),
                        owed = FALSE
                  WHERE id = %(id)s AND {_OWED}""", {"id": row["id"]})
    return True


def _refusal(st: dict, slots: Optional[Tuple[int, int]], name: Optional[str],
             volume: Optional[float], set_rate: Optional[int]) -> Optional[_Refusal]:
    """What HQPlayer, as `st` reads after a put-back, did not take: (the
    filter's `name` when the slots do not hold `slots`, the `volume` when it
    does not read it, whether it still reads `set_rate` — the output rate a
    sitting set at Auto, AB-4) — or None when it took them all."""
    filt = name if slots is not None and (st["filterNx"], st["filter1x"]) != slots else None
    vol = volume if volume is not None and abs(st["volume"] - volume) > _DB_EPS else None
    rate = set_rate is not None and st["rate"] == set_rate
    return None if filt is None and vol is None and not rate else (filt, vol, rate)


def _refused_again(row_id: int, refused: _Refusal) -> bool:
    """Note a refusal of this row's put-back; True when it is the same as
    the one before — the second (AB-1-DESIGN §17): no third is sent. A
    volume is the same within a read's step: the live put-back holds
    HQPlayer's float, the row its NUMERIC(6,2)."""
    with _lock:
        last = _refusals.get(row_id)
        _refusals[row_id] = refused
    return (last is not None and last[0] == refused[0] and last[2] == refused[2]
            and (last[1] is None) == (refused[1] is None)
            and (last[1] is None or abs(last[1] - refused[1]) <= _DB_EPS))


def _close_refused(row: dict, refused: _Refusal) -> None:
    """Refused twice alike: the row is closed as left however the sitting
    ended — nothing owed, the person sets it in HQPlayer, its pick kept —
    and said once (refused_notice)."""
    filt, volume, rate = refused
    db_execute(f"""UPDATE hqp_ab_sittings
                    SET ended = 'left', ended_at = coalesce(ended_at, now()),
                        owed = FALSE, refused_at = now(),
                        refused_filter = %(f)s, refused_volume = %(v)s, refused_rate = %(r)s
                  WHERE id = %(id)s AND {_OWED}""", {"id": row["id"], "f": filt, "v": volume, "r": rate})
    with _lock:
        _refusals.pop(row["id"], None)
    db_execute("NOTIFY sautium_notices")
    logger.warning("Comparison %s: HQPlayer refused its put-back twice (filter %s, volume %s, "
                   "output rate %s) — left to the owner", row["id"], filt, volume, rate)


def left_on_notice() -> Optional[dict]:
    """The newest sitting another controller took HQPlayer from, a filter it
    set left there in place of his own (`left_on`, AB-4 O6): a report (the
    notices channel drops it once seen) offering his own back — written
    only on his tap (POST /api/hqplayer/filter)."""
    row = db_query_one("""
        SELECT s.ended_at, s.left_on, s.champion, s.before_filter_nx, s.before_filter_1x, s.form::text AS form,
               s.slot::text AS slot, s.mode::text AS mode, e.name AS hqplayer
          FROM hqp_ab_sittings s JOIN hqp_endpoints e ON e.id = s.hqp_endpoint_id
         WHERE s.left_on IS NOT NULL ORDER BY s.ended_at DESC LIMIT 1""")
    if row is None:
        return None
    yours = (row["champion"] if row["form"] == "chain"
             else row["before_filter_1x"] if row["slot"] == "1x" else row["before_filter_nx"])
    return {"since": row["ended_at"],
            "data": {"left_on": row["left_on"], "yours": yours, "slot": row["slot"], "mode": row["mode"],
                     "hqplayer": row["hqplayer"]}}


def refused_notice() -> Optional[dict]:
    """The newest put-back HQPlayer refused twice: a report (the notices
    channel drops it once seen) naming what to set in HQPlayer and where."""
    row = db_query_one("""
        SELECT s.refused_at, s.refused_filter, s.refused_volume, s.refused_rate, s.mode::text AS mode,
               s.slot::text AS slot, e.name AS hqplayer
          FROM hqp_ab_sittings s JOIN hqp_endpoints e ON e.id = s.hqp_endpoint_id
         WHERE s.refused_at IS NOT NULL ORDER BY s.refused_at DESC LIMIT 1""")
    if row is None:
        return None
    return {"since": row["refused_at"],
            "data": {"filter": row["refused_filter"],
                     "volume": None if row["refused_volume"] is None else float(row["refused_volume"]),
                     "rate": row["refused_rate"],
                     "mode": row["mode"], "slot": row["slot"], "hqplayer": row["hqplayer"]}}


def left_by_person(host: str, port: int) -> None:
    """A person's DSP change or switch away supersedes what a sitting cut
    short still owes: its row closes as left, and nothing is put back over
    what they set. A sitting going in this process owes nothing yet, and a
    row being put back is left to that put-back's end (_putting): a switch
    away never closes as left a row put back. The database failing costs
    that record, never the person's change."""
    if running():
        return
    import hqp_library
    with _lock:
        putting = list(_putting)
    try:
        ep = hqp_library.endpoint_by_address(host, port)
        if ep is None:
            return
        db_execute(f"""UPDATE hqp_ab_sittings
                        SET ended = coalesce(ended, 'left'), ended_at = coalesce(ended_at, now()),
                            owed = FALSE
                      WHERE hqp_endpoint_id = %(e)s AND {_OWED} AND NOT (id = ANY(%(p)s))""",
                   {"e": ep["id"], "p": putting})
    except psycopg2.Error as e:
        logger.warning("HQPlayer A/B: a sitting cut short not recorded as left to the owner: %s", e)


def adopt() -> Dict[str, Any]:
    """The result's "Make it my filter" — the pair's other filter, or the
    chain's winner (AB-5) — into the context's slot, through the one DSP
    change path (the hold is over)."""
    from playback.hqp_backend import change_dsp
    s = _sitting
    if s is not None and s.thread is not None:
        s.thread.join(15)          # the result shows a moment before the hold is let go
    with _lock:
        if s is None or s.result is None or not s.result.get("make") or running():
            raise Refused("Nothing to make your filter now")
        offered = s.result
        s.result = {**offered, "make": False}       # taken: a second tap finds nothing to make
    name = s.pair.other if s.pair is not None else offered["picked"]
    knobs = ({"filter": s.before["nx"], "filter1x": name} if s.ctx["slot"] == "1x"
             else {"filter": name, "filter1x": s.before["1x"]})
    try:
        out = change_dsp({k: v for k, v in knobs.items() if v is not None})
    except Exception:
        s.result = offered                          # not made: offered still
        raise
    if out["failed"]:
        s.result = offered                          # HQPlayer refused it: its word is in `out`
        return out
    if s.pair is None:
        # the chain's lighter one, his by this tap alone, is his pick now
        s._note_row(picked=name)
    s.result = {**s.result, "made": True, "make": False}
    s.seq += 1
    return out
