"""Whether HQPlayer reaches its output rate from the tracks the queue still
has to play: the rule behind the HQPlayer screen's line, the notice
`hqplayer.rate_check` and the verdict `rate_refused`, and every word they
say.

HQPlayer takes a Play and stops at once on a track whose source rate the
filter that runs it, or in SDM mode its modulator, does not convert to the
chosen output rate; its log names the combination, the source's rate over
the output rate ("Requested filter not possible with this rate combination
…, stop"), or, from a filter it built first, "clHQPlayerEngine::Execute():
lInRate > lOutRate". The rule takes each distinct PCM source rate still to
play:

- Nothing is said in the mode [source] or at the rate Auto.
- While HQPlayer's adaptive output rate is grayed or checked it picks the
  rate as it plays (§4.2), the chosen rate a default and a ceiling (§4.4):
  grayed, the default rate or a lower one the filter and the DAC take;
  checked, a multiple of the source's base rate. Each source is then judged
  against the rates HQPlayer lists for the mode (GetRates) up to that
  ceiling — checked, those of the source's family alone — by the filter's
  class and the modulator's refusals below (B-32): where none is left,
  HQPlayer finds no rate and stops ("No suitable output rate for 96000,
  stop"). What is missing is named in HQPlayer's terms, the first that
  holds: no rate of the source's family in the list (in SDM, for the 48k
  family, "48k DSD" off for the output), the ceiling under the family's
  rate the filter and the modulator take, or the modulator refused at every
  rate of the family up to the ceiling. Anything else is not said.
- In SDM mode the modulator comes first: an output rate the atlas measured
  it refused, for a source of the family the refusal was measured from, on
  the engine the atlas shows this HQPlayer's modulators from
  (hqp_atlas.Atlas.engine_for) — never stretched to another rate or family.
- Else the filter that runs the source (`running_slot`), by the ratio class
  HQPlayer describes it with: `2^x` does not reach an output rate above the
  source that is no power-of-two multiple of it, `Int` one that is no
  integer multiple; `Any` and `1:1` set no limit the rule reads (none, the
  `1:1` filter, plays a PCM track at its own rate whatever rate is set).
  HQPlayer 5 describes no class, and a description not read gives none:
  nothing is said.
- And what Sautium measured on HQPlayer engine 6.2.4 (UP_ENGINE, Desktop,
  PCM mode, 2026-10-19), said on an HQPlayer of that major alone, naming
  the engine: of the four filters tried whose class HQPlayer writes with
  "up", none was refused at 1:1 or upward, and every one but sinc-M was
  stopped under the source's rate (×½, the one downward ratio tried).
  "Will stop" is said of a filter measured stopping alone: under the
  source's rate, at any downward ratio, the three HQPlayer stopped
  (UP_REFUSED) will stop ("down"), and an "up" filter not tried may
  ("may") — until a measurement moves its name. sinc-M, which converted
  352.8 kHz to 176.4 kHz and was never stopped, gets the class's words and
  that conversion without a stop under a source of its family
  (`Check.notes`). sinc-Mx, never tried there, is an "up" filter not tried:
  the atlas compared it with sinc-M only into 705.6 and 768 kHz, so what
  sinc-M did under the source's rate says nothing of it. FFT and FIR, without
  "up", were refused at 1:1: said of those two names alone ("one"). Under
  the source's rate a filter without "up" is not judged: FFT, FIR and
  poly-sinc-ext2 played there.

Where the adaptive output rate is not known (an HQPlayer on another
machine), every claim is hedged: the fixed rate's "unless its adaptive output
rate is on", and the adaptive rule's, judged as grayed (the wider of the two:
a source it finds no rate for, checked finds none for either), "if" it is.
A stop there that HQPlayer's log does not name (`stopped`, `verdict`) is
judged by the fixed rate's rule and by the adaptive rule as checked, the
narrower, and its words name both ways out, each under its "if": the rate to
pick if HQPlayer picks the rate itself, and the fix if it does not (since
2026-12-15, B-465). DSD and streamed tracks are not checked
before they play: a DSD file reaches the filter at a PCM rate HQPlayer
names only as it converts it — its log's "Rate:" (176.4 kHz for DSD64 on
6.2.4), never assumed here — and a stream's rate is known only once its
bytes are in hand. After the fact a DSD track is judged in PCM mode by that
rate, as HQPlayer's log names it (`Sources.of_dsd`), and a provider's stream
by the rate its bytes declare (the media proxy's `source_rate`).

The words state HQPlayer's description, the arithmetic and what was
measured, never a reading of the class beyond it ("made for upsampling, not
for decimation" is the plain sense of the measured stops); a rate is named
as the HQPlayer screen names it
(hqp_atlas.rate_name), and a phrase is wire-ready, as hqp_atlas's are. Pure:
no database, no HQPlayer, no file.
"""

from typing import Any, Dict, List, Mapping, NamedTuple, Optional, Tuple

from hqp_atlas import AND, engine_version, rate_name, wire

# -- The words -------------------------------------------------------------------
# Every string the rate check says, one place: {x} is a value from HQPlayer, the
# queue or the atlas file; the rest is literal.

FILTER_LINE = {
    "2^x": "HQPlayer describes {filter} as {ratio}: {out} is no power-of-two multiple of {of}, "
           "so HQPlayer will stop on the {tracks} tracks in the queue",
    "Int": "HQPlayer describes {filter} as {ratio}: {out} is no integer multiple of {of}, "
           "so HQPlayer will stop on the {tracks} tracks in the queue",
}
# What was measured on UP_ENGINE: an "up" filter under the source's rate, and
# FFT or FIR at 1:1 — the measurement said as such, its plain sense ("made for
# upsampling, not for decimation") Sautium's, never inside HQPlayer's
# description. "Will stop" from the filter's own measured stop, "may" for one
# not tried, from the others'
DOWN_LINE = ("HQPlayer describes {filter} as {ratio}. On engine {engine} HQPlayer stopped with {filter} under the "
             "source's rate, so it will stop on the {tracks} tracks in the queue at {out}")
MAY_LINE = ("HQPlayer describes {filter} as {ratio}. Of the “up” filters tried on engine {engine}, HQPlayer stopped "
            "with all but sinc-M under the source's rate; {filter} was not tried there, so HQPlayer may stop on the "
            "{tracks} tracks in the queue at {out}")
ONE_LINE = ("HQPlayer refused {filter} at the source's own rate (1:1) on engine {engine}, so it will stop on the "
            "{tracks} tracks in the queue")
# Under the source's rate, within its family: sinc-M the class's words, the
# one downward conversion measured, and no stop
DOWN_NOTE = ("HQPlayer describes {filter} as {ratio}, and the {tracks} tracks in the queue are above {out}. "
             "Filters described with “up” are made for upsampling, not for decimation; on engine {engine} "
             "HQPlayer converted 352.8 kHz to 176.4 kHz with {filter} and did not stop.")
MODULATOR_LINE = ("HQPlayer refused {modulator} at {rate} on engine {engine}, so it will stop on the "
                  "{tracks} tracks in the queue")
FILTER_UNLESS = " unless its adaptive output rate is on"
MODULATOR_UNLESS = " unless its adaptive output rate picks another rate"
END = "."
FILTER_FIX = ("Pick a filter HQPlayer describes as Any, or turn on adaptive output rate in HQPlayer's "
              "own settings (Output){if_off}{or_rate}.")
IF_OFF = " if it is off"
OR_RATE = ", or pick {rate}"
DOWN_FIX = ("Filters described with “up” are made for upsampling, not for decimation: pick one HQPlayer "
            "describes without “up”, or as the output rate the tracks' own or a power-of-two multiple of it.")
# A verdict's: its one track, by the rate that reached the filter — its own (the "up"
# filters tried played 1:1 and ×2), or a DSD track's converted rate ×2 or more (1:1
# from it was not tried)
VERDICT_DOWN_FIX = ("Filters described with “up” are made for upsampling, not for decimation: pick one HQPlayer "
                    "describes without “up”, or as the output rate {rates}.")
OWN_RATES = "{rate} or a power-of-two multiple of it"
STAGE_RATES = "twice {rate} or a higher power-of-two multiple of it"
ONE_FIX = "Pick another filter, or another output rate."
MODULATOR_FIX = "Pick another modulator, or another output rate."
NOT_CHECKED = {
    (True, False): "The DSD tracks in the queue are not checked.",
    (False, True): "The streamed tracks in the queue are not checked: their rate is known only once they play.",
    (True, True): "The DSD and streamed tracks in the queue are not checked.",
}
NOTICE_TITLE = "Some tracks in the queue cannot play at {out}"
# A queue whose every finding is an "up" filter not tried
NOTICE_TITLE_MAY = "Some tracks in the queue may not play at {out}"
VERDICT_TITLE = "HQPlayer refused the rate combination"
VERDICT_FILTER = {
    "2^x": "HQPlayer describes {filter} as {ratio}: {out} is no power-of-two multiple of {of}, "
           "and HQPlayer stopped on this track.",
    "Int": "HQPlayer describes {filter} as {ratio}: {out} is no integer multiple of {of}, "
           "and HQPlayer stopped on this track.",
    "down": "HQPlayer describes {filter} as {ratio}: {out} is under {of}, and HQPlayer stopped on this track.",
}
VERDICT_ONE = ("HQPlayer refused {filter} at the source's own rate (1:1) on engine {engine}, and it stopped on "
               "this {source} track.")
# A DSD track's source in a verdict: the PCM rate HQPlayer's log names it converted to
STAGE = "the {stage} HQPlayer converted this {dsd} track to"
VERDICT_MODULATOR = ("HQPlayer refused {modulator} at {rate} on engine {engine}, and it stopped on this "
                     "{source} track.")
VERDICT_LINE = "HQPlayer stopped on it: “{line}”."
VERDICT_LOG = " HQPlayer's log: “{line}”."
LINE_FIX = {"sdm": "Pick another filter, modulator or output rate.",
            "pcm": "Pick another filter or output rate."}
LOG_CAUSE = "HQPlayer refused this rate combination."
# HQPlayer's line where its adaptive output rate finds none (Desktop 6.1.1 on)
NO_RATE = "No suitable output rate for "
# The adaptive output rate's (B-32): its lead, said ("on") or hedged ("if"), then
# the piece missing, by the family's name as HQPlayer's settings name it ("48k DSD")
RATE_LEAD = {False: "HQPlayer picks the output rate itself, up to {out} (adaptive output rate):",
             True: "If HQPlayer picks the output rate itself, up to {out} (adaptive output rate),"}
RATE_LINE = {
    "family": "{lead} it lists no rate of the {family} family{dsd}, so it will stop on the {tracks} tracks "
              "in the queue.",
    "ceiling": "{lead} the {family} family's rate it can play the {tracks} tracks in the queue at is {above}, "
               "above it, so it will stop on them.",
    "modulator": "{lead} it refused {modulator} at {refused} on engine {engine}, the {family} family's rates up "
                 "to it, so it will stop on the {tracks} tracks in the queue.",
}
DSD_OFF = " (“{family} DSD” is off for this output)"
RATE_FIX = {
    "family": "Pick another output rate, or turn off adaptive output rate in HQPlayer's own settings (Output).",
    "dsd": "Turn on “{family} DSD” for this output in HQPlayer's own settings (Output).",
    "ceiling": "Pick {above} as the output rate: HQPlayer then picks every family's rate up to it.",
    "modulator": "Pick another modulator, or another output rate.",
}
NOTICE_TITLE_RATE = "HQPlayer finds no output rate for some tracks in the queue"
VERDICT_RATE = {
    "family": "{lead} it lists no rate of the {family} family{dsd}, and it stopped on this {source} track.",
    "ceiling": "{lead} the {family} family's rate it can play this {source} track at is {above}, above it, "
               "and it stopped on the track.",
    "modulator": "{lead} it refused {modulator} at {refused} on engine {engine}, the {family} family's rates up "
                 "to it, and it stopped on this {source} track.",
}
OR = " or "
# A stop HQPlayer's log does not name, its adaptive output rate not known — an
# HQPlayer on another machine (B-465): what the rates show, then each way out
# under its own "if"
VERDICT_CROSS = "{out} is no rate of the {family} family, and HQPlayer stopped on this {source} track."
VERDICT_STOPPED = "HQPlayer stopped on this {source} track."
VERDICT_RATE_IF = {
    "family": "{lead} it lists no rate of the {family} family{dsd}.",
    "ceiling": "{lead} the {family} family's rate it can play this track at is {above}, above it.",
    "modulator": "{lead} it refused {modulator} at {refused} on engine {engine}, the {family} family's rates up "
                 "to it.",
}
IF_PICKS = {
    "ceiling": "If HQPlayer picks the output rate itself, pick {above} as the output rate: it then picks every "
               "family's rate up to it.",
    "family": "If HQPlayer picks the output rate itself, pick another output rate, or turn that off in its own "
              "settings (Output).",
    "dsd": "If HQPlayer picks the output rate itself, turn on “{family} DSD” for this output in its own settings "
           "(Output).",
    "modulator": "If HQPlayer picks the output rate itself, pick another modulator, or another output rate.",
}
IF_NOT = "If it does not, {fix}"
# Never "turn on adaptive output rate" here: on at the chosen rate, it is the
# stop the "if" before it names (B-465: under 45.1584 MHz)
IF_NOT_ANY = "If it does not, pick a filter HQPlayer describes as Any{or_rate}."
IF_NOT_DOWN = "If it does not, pick a filter HQPlayer describes without “up”, or as the output rate {rates}."
IF_NOT_LOG = "If it does not, HQPlayer's log names the reason."

BASE_LIMIT = 50_000       # a source under it runs the 1x filter (running_slot)
# The adaptive output rate's states in which HQPlayer picks the rate as it
# plays — grayed took 705.6 kHz for a 44.1 kHz source under a 768 kHz
# default and a 2^x filter (Desktop 6.2.4, 2026-10-18)
PICKS_RATE = frozenset({"grayed", "checked"})
# The engine "up" was measured on (the module's docstring): 44.1 kHz up ×2
# and at 1:1, 88.2 and 352.8 kHz at 1:1 and down ×½, DSD64 to 352.8 and
# 88.2 kHz, with closed-form, sinc-medium, poly-sinc-ext2-short and sinc-M
# ("up"), FFT, FIR, poly-sinc-ext2 and none in both filter slots, the
# adaptive output rate off
UP_ENGINE = "6.2.4"
# The "up" filters HQPlayer stopped under the source's rate: they will stop. An
# "up" filter not tried may, until a measurement moves its name here
UP_REFUSED = frozenset({"closed-form", "sinc-medium", "poly-sinc-ext2-short"})
# The one "up" filter HQPlayer converted downward with and never stopped there.
# Not sinc-Mx: the atlas compared the two only into 705.6 and 768 kHz
UP_PLAYS = frozenset({"sinc-M"})
# The two findings under the source's rate — a stop measured and one that may
# come — given one fix, and said alike once HQPlayer stopped
DOWNWARD = frozenset({"down", "may"})
# The filters without "up" HQPlayer refused at 1:1 — the others of their
# classes (2^x, Int) were not tried
REFUSES_ONE = frozenset({"FFT", "FIR"})


# -- What runs, and what reaches ---------------------------------------------------

def mode_kind(name: Optional[str]) -> Optional[str]:
    """'pcm' or 'sdm' for a mode's name; None for [source]."""
    n = (name or "").upper()
    if n == "PCM":
        return "pcm"
    if "SDM" in n or "DSD" in n:
        return "sdm"
    return None


def same_family(rate_hz: int, src_rate: int) -> bool:
    """An output rate the source reaches by a whole power of two — its own
    family (44.1 kHz: 88.2 kHz … 44.1k × 1024); a rate of another family
    takes an asynchronous conversion."""
    high, low = max(rate_hz, src_rate), min(rate_hz, src_rate)
    if low <= 0 or high % low:
        return False
    ratio = high // low
    return ratio & (ratio - 1) == 0


def running_slot(nx: Any, x1: Any, src_rate: int) -> Any:
    """Which of HQPlayer's two filter slots runs a source: the 1x one when it
    is set (`x1` not None) and the source is under 50 kHz — 22.05 and 32 kHz
    as much as 44.1 and 48 (HQPlayer Desktop manual 6.1, §4.6: the 1x
    selection covers every source rate under 50 kHz, the base rates) — the
    Nx one otherwise."""
    return x1 if x1 is not None and src_rate < BASE_LIMIT else nx


def measured_on(engine: Optional[str]) -> Optional[str]:
    """UP_ENGINE when HQPlayer reports an engine of its major — what was
    measured there speaks there alone, as the atlas's modulators keep to
    their major (hqp_atlas.Atlas.engine_for); None for another major or
    none reported."""
    own = engine_version(engine)
    return UP_ENGINE if own and own[0] == engine_version(UP_ENGINE)[0] else None


# -- The rule ----------------------------------------------------------------------

class Filter(NamedTuple):
    name: str
    ratio: Optional[str]       # HQPlayer's class: "1:1", "Int", "Any", "2^x"; None: none read
    up: bool = False           # " up" after it (PCM mode)

    def described(self) -> str:
        return self.ratio + (" up" if self.up else "")


def refusal(f: Filter, src_rate: int, rate_out: int, measured: Optional[str], stage: bool = False) -> Optional[str]:
    """Why HQPlayer stops `f` converting `src_rate` to `rate_out`, by the
    class it describes `f` with and what `measured` (measured_on) holds:
    "class" — the class's arithmetic does not reach an output above the
    source; "down" — an "up" filter HQPlayer stopped under the source's
    rate; "may" — an "up" filter not tried there, sinc-M aside;
    "one" — FFT or FIR at 1:1, from a PCM source (`stage`: the rate HQPlayer
    converted a DSD track to, never tried at 1:1). None: nothing says it
    stops."""
    if rate_out < src_rate:
        if not (measured and f.up) or f.name in UP_PLAYS:
            return None
        return "down" if f.name in UP_REFUSED else "may"
    if rate_out == src_rate:
        return "one" if measured and not stage and f.name in REFUSES_ONE else None
    if f.ratio == "2^x" and not same_family(rate_out, src_rate):
        return "class"
    if f.ratio == "Int" and rate_out % src_rate:
        return "class"
    return None


class Inputs(NamedTuple):
    mode: Optional[str]                  # "pcm", "sdm"; None: [source], or not read
    rate: int                            # the chosen output rate, Hz; 0: Auto
    adaptive: Optional[str]              # its box: "not checked", "grayed", "checked"; None: not known
    nx: Optional[Filter]
    x1: Optional[Filter]                 # None: no 1x filter set
    rates: Tuple[int, ...] = ()          # HQPlayer's rate list (GetRates): the fix that names one, the adaptive rule
    modulator: Optional[str] = None      # SDM
    refused: Mapping[int, int] = {}      # its refused output rates → the source rate each was measured from
    engine: Optional[str] = None         # the atlas engine they were measured on
    measured: Optional[str] = None       # UP_ENGINE on an HQPlayer of its major (measured_on)


class Sources(NamedTuple):
    """The queue's slots from the one HQPlayer reads to the end, as
    playback.hqp_load.sources reads them."""
    pcm: Mapping[int, int]               # source rate → slots
    dsd: int = 0
    streamed: int = 0
    first: Optional[int] = None          # the PCM rate of the slot HQPlayer reads
    first_dsd: Optional[int] = None      # the DSD rate of that slot, when it holds a DSD file
    # A verdict's DSD track: its DSD rate, `pcm` holding the one rate HQPlayer's
    # log named it converted the track to
    of_dsd: Optional[int] = None


class Group(NamedTuple):
    cause: str                           # "modulator" | "filter" | "rate" (the adaptive output rate's)
    name: str                            # the filter's or the modulator's; "" for a rate's but its "modulator"
    ratio: str                           # the class as HQPlayer writes it; "" for a modulator or a rate
    sources: Tuple[int, ...]             # ascending
    why: str = ""                        # a filter's: "class", "down", "may", "one" (refusal); a note's:
                                         # "plays" (sinc-M); a rate's: "family", "ceiling", "modulator" (no_rate)
    rate: int = 0                        # a rate's: the family's base, or for "ceiling" the rate above it
    refused: Tuple[int, ...] = ()        # a rate's "modulator": the rates the modulator was refused at


class Check(NamedTuple):
    mode: Optional[str]
    rate: int
    groups: Tuple[Group, ...]            # the modulator's first, then by their lowest source
    hedged: bool                         # the adaptive output rate not known
    dsd: bool                            # DSD tracks still to play, not checked
    streamed: bool                       # streamed ones, not checked
    started_refused: bool                # the slot HQPlayer reads is among those a finding says will stop
    # (started_may, below: the filter a "may" names for it)
    fix_rate: Optional[int]              # a rate of HQPlayer's list every refused track reaches
    engine: Optional[str]
    key: tuple                           # the setting: mode, rate, both slots (1x unset = Nx's), modulator,
    #                                      adaptive
    measured: Optional[str] = None       # UP_ENGINE where its measurements speak
    notes: Tuple[Group, ...] = ()        # sinc-M under the source's rate: the screen's words, no stop
    first: Optional[int] = None          # the PCM rate of the slot HQPlayer reads (Sources.first)
    started_may: Optional[str] = None
    # HQPlayer's rate list where the adaptive rule judged against it (Inputs.rates;
    # empty where that rule is off, the list then the fix's words alone): read anew
    # with no knob of `key` moved — "48k DSD" or the device set in its own window —
    # it moves that rule's findings, so a notice's onset is new for it as for the
    # key (B-271). Not part of `key`: what HQPlayer was heard playing at a setting
    # (HqpBackend.rate_heard) holds whatever rates it lists
    rates: Tuple[int, ...] = ()
    # A stop's (stopped), the adaptive output rate not known: the highest rate of
    # the slot's family HQPlayer lists above the chosen one, of another family,
    # that the filter and the modulator take
    top: Optional[int] = None


def check(inp: Inputs, src: Sources) -> Check:
    """The rule (the module's docstring) over the source rates still to play."""
    # An unset 1x slot leaves the Nx filter running every source (running_slot): the
    # setting of that filter in both
    x1 = inp.x1 or inp.nx
    key = (inp.mode, inp.rate, x1.name if x1 else None, inp.nx.name if inp.nx else None, inp.modulator,
           inp.adaptive)
    silent = inp.mode is None or not inp.rate
    fixed = not silent and inp.adaptive not in PICKS_RATE
    fs_in = inp.refused.get(inp.rate) if inp.mode == "sdm" and inp.modulator else None
    found: Dict[tuple, List[int]] = {}
    noted: Dict[tuple, List[int]] = {}
    unplaced: Dict[tuple, List[int]] = {}
    for s in () if silent or inp.adaptive == "not checked" else sorted(src.pcm):
        why = no_rate(inp, s, stage=src.of_dsd is not None)
        if why:
            unplaced.setdefault(why, []).append(s)
    for s in sorted(src.pcm) if fixed else ():
        if fs_in is not None and same_family(s, fs_in):
            found.setdefault(("modulator", inp.modulator, "", ""), []).append(s)
            continue
        f = running_slot(inp.nx, inp.x1, s)
        if f is None or not f.ratio:
            continue
        why = refusal(f, s, inp.rate, inp.measured, stage=src.of_dsd is not None)
        if why:
            found.setdefault(("filter", f.name, f.described(), why), []).append(s)
        elif inp.measured and f.up and f.name in UP_PLAYS and inp.rate < s and same_family(inp.rate, s):
            noted.setdefault(("filter", f.name, f.described(), "plays"), []).append(s)
    groups = sorted((Group(*k[:3], tuple(v), k[3]) for k, v in found.items()),
                    key=lambda g: (g.cause != "modulator", g.sources[0]))
    fix_rate = _fix_rate(inp, src, groups)
    # the adaptive output rate's after the fixed rate's: where it is not
    # known, a stop is the fixed rate's first
    groups += sorted((Group("rate", inp.modulator if k[0] == "modulator" else "", "", tuple(v), k[0], k[1],
                            k[2]) for k, v in unplaced.items()), key=lambda g: g.sources[0])
    will = {s for g in groups if g.why != "may" for s in g.sources}
    may = {s: g.name for g in groups if g.why == "may" for s in g.sources}
    return Check(inp.mode, inp.rate, tuple(groups), inp.adaptive is None,
                 not silent and src.dsd > 0, not silent and src.streamed > 0,
                 src.first in will, fix_rate, inp.engine, key, inp.measured,
                 tuple(Group(*k[:3], tuple(v), k[3]) for k, v in noted.items()), src.first, may.get(src.first),
                 inp.rates if inp.adaptive != "not checked" else ())


def no_rate(inp: Inputs, s: int, stage: bool = False) -> Optional[Tuple[str, int, Tuple[int, ...]]]:
    """With the adaptive output rate on, why HQPlayer finds no output rate
    for the PCM source `s` (the module's docstring), among the rates of its
    list up to the chosen one: a rate the filter and the modulator take is
    one — under the source, by what was measured alone (refusal: an "up"
    filter's "may" is no claim of a stop, so it takes): (why, rate, refused) —
    "family" and the family's base, where its list holds no rate of the
    source's family; "ceiling" and the lowest rate of the family above the
    chosen one the filter and the modulator take; "modulator" and the base,
    with the rates of the family up to the chosen one the modulator was
    refused at, where that is every one. None: a rate is left, or none of
    these is what is missing, or HQPlayer's list was not read. Not known
    (None), it is judged as grayed.
    `stage`: `s` is the rate HQPlayer converted a DSD track to (refusal)."""
    base = _base(s)
    # 44.1k and 48k alone: which family HQPlayer's own picker takes a 32 kHz
    # source to is not measured, so no stop is claimed for one
    if base not in (44100, 48000) or not inp.rates:
        return None
    f = running_slot(inp.nx, inp.x1, s)
    own = inp.adaptive == "checked"
    if any(_takes(inp, s, r, stage) for r in inp.rates if r <= inp.rate and (not own or _base(r) == base)):
        return None
    family = [r for r in inp.rates if _base(r) == base]
    if not family:
        return "family", base, ()
    above = [r for r in family if r > inp.rate and r >= s and _takes(inp, s, r, stage)]
    if above:
        return "ceiling", min(above), ()
    under = [r for r in family if r <= inp.rate]
    # the modulator's alone: the filter takes each of them, so another modulator would
    if inp.mode == "sdm" and inp.modulator and under and all(_refuses(inp, s, r) and not (
            f is not None and f.ratio and refusal(f, s, r, inp.measured, stage) not in (None, "may"))
            for r in under):
        return "modulator", base, tuple(under)
    return None


def _refuses(inp: Inputs, s: int, r: int) -> bool:
    """In SDM, the modulator measured refusing the output rate `r` for the
    source `s`'s family."""
    fs_in = inp.refused.get(r) if inp.mode == "sdm" and inp.modulator else None
    return fs_in is not None and same_family(s, fs_in)


def _takes(inp: Inputs, s: int, r: int, stage: bool = False) -> bool:
    """HQPlayer converts the PCM source `s` to the output rate `r`, as far as
    the rule reads: the filter that runs it reaches `r` — under the source by
    what was measured alone (an "up" filter's "may" is no claim of a stop) —
    and the modulator was not measured refusing it (`stage`: refusal's)."""
    f = running_slot(inp.nx, inp.x1, s)
    why = refusal(f, s, r, inp.measured, stage) if f is not None and f.ratio else None
    return why in (None, "may") and not _refuses(inp, s, r)


def stopped(inp: Inputs, src: Sources) -> Check:
    """The check a stop at the start is judged by (verdict): `check`, and,
    where the adaptive output rate is not known — an HQPlayer on another
    machine, whose settings this node does not read — what HQPlayer picking
    the rate itself would explain too: the adaptive rule's findings judged as
    checked, the state that keeps to the source's family (it finds no rate
    wherever grayed finds none), and, for the slot read when the chosen rate
    is of another family, the highest rate of the slot's family HQPlayer
    lists above the chosen one that the filter and the modulator take
    (`top`): chosen, it leaves HQPlayer every rate of both families up to it
    — Desktop 6.4.2 with adaptive output rate checked stopped a 48 kHz stream
    under 45.1584 MHz ("No suitable output rate for 48000") and played it
    under 49.152 MHz (the owner's, 2026-12-15, B-465). `top` is named where
    the checked rule finds no stop too — a rate of the family under the
    chosen one listed: that stop is evidence the rule does not cover (in SDM
    HQPlayer may keep to the chosen rate's multiple), and the rate to pick
    stands on what was heard, said under its "if" (_either_way)."""
    c = check(inp, src)
    if inp.adaptive is not None or inp.mode is None or not inp.rate:
        return c
    s, stage = src.first, src.of_dsd is not None
    top = max((r for r in inp.rates if r > inp.rate and _base(r) == _base(s) and _takes(inp, s, r, stage)),
              default=None) if s and _base(s) in (44100, 48000) and not same_family(inp.rate, s) else None
    own = check(inp._replace(adaptive="checked"), src)
    return c._replace(groups=tuple(g for g in c.groups if g.cause != "rate") + own.groups, top=top)


def _base(hz: int) -> Optional[int]:
    """The base of the family a rate is of: 44.1k, 48k or 32k."""
    return next((b for b in (44100, 48000, 32000) if same_family(hz, b)), None)


def _fix_rate(inp: Inputs, src: Sources, groups: List[Group]) -> Optional[int]:
    """The rate the filter's fix names: only when every PCM track still to
    play is refused by the filter's class, all of one family, and HQPlayer
    lists that family's rate at the chosen rate's multiple — one every
    refused track reaches, no measured refusal stops there (FFT or FIR at
    1:1), and in SDM one the modulator was not measured refusing them at."""
    if not groups or any(g.why != "class" for g in groups):
        return None
    refused = sorted({s for g in groups for s in g.sources})
    if len(refused) != len(src.pcm):
        return None
    bases, own = {_base(s) for s in refused}, _base(inp.rate)
    if len(bases) != 1 or None in bases or own is None:
        return None
    other = bases.pop() * (inp.rate // own)
    if other == inp.rate or other not in inp.rates or other < refused[-1]:
        return None
    if any(refusal(running_slot(inp.nx, inp.x1, s), s, other, inp.measured) for s in refused):
        return None
    fs_in = inp.refused.get(other) if inp.mode == "sdm" and inp.modulator else None
    if fs_in is not None and same_family(refused[0], fs_in):
        return None
    return other


# -- The inputs from HQPlayer's answers ---------------------------------------------

def inputs(state: Mapping[str, Any], modes: List[dict], rates: List[dict], filters: List[dict],
           shapers: List[dict], *, adaptive: Optional[str], atlas: Any = None,
           engine: Optional[str] = None, published: bool = False) -> Inputs:
    """The rule's inputs from what HQPlayer answered: its State (indices into
    the lists of the mode it is in) and those lists, as hqplayer_client
    returns them — the one mapping the screen, the notice and the verdict
    share. `adaptive`: the adaptive output rate as HQPlayer saved it, by the
    manual's names for its box's states ("not checked", "grayed",
    "checked"), None where it is not known. `atlas` (hqp_atlas.Atlas) gives
    an SDM modulator's refused rates on the engine it shows HQPlayer's
    (`engine`, as GetInfo reports it, which also says whether what was
    measured on UP_ENGINE speaks: measured_on); `published`, only an entry
    whose release has a date, what the site published — a file at the
    shipped path may be one put there before its release, and then it gives
    nothing at all."""
    mode = mode_kind(next((m["name"] for m in modes if m["index"] == state.get("mode")), None))
    rate = next((r["rate"] for r in rates if r["index"] == state.get("rate")), 0)
    by_index = {f["index"]: f for f in filters}

    def slot(index: Optional[int]) -> Optional[Filter]:
        f = by_index.get(index)
        if f is None:
            return None
        parsed = f.get("parsed") or {}
        return Filter(f["name"], parsed.get("ratio"), bool(parsed.get("up")))

    modulator = (next((s["name"] for s in shapers if s["index"] == state.get("shaper")), None)
                 if mode == "sdm" else None)
    shown = atlas.engine_for(engine, "modulator", published=published) if atlas is not None and modulator else None
    found = atlas.lookup("modulator", modulator, shown, "sdm") if shown is not None else None
    entry = found.entry if found is not None else None
    if published and (entry is None or not atlas.releases[entry["release"]]):
        entry = shown = None
    refused = {int(r): int(v["fs_in"]) for r, v in entry["rates_refused"].items()} if entry is not None else {}
    x1 = state.get("filter1x")
    return Inputs(mode, rate, adaptive, slot(state.get("filterNx")),
                  slot(x1) if x1 is not None and x1 >= 0 else None,
                  tuple(r["rate"] for r in rates if r["rate"] > 0), modulator, refused, shown,
                  measured_on(engine))


# -- The words of a check ----------------------------------------------------------

def _names(rates: Tuple[int, ...], last: str) -> str:
    """Rates as the screen names them, ascending: "a", "a and b", "a, b and c"
    — or with "or"."""
    names = [rate_name(r) for r in rates]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + last + names[-1]


def _family(hz: int) -> str:
    """A family as HQPlayer's settings name it: "44.1k", "48k", "32k"."""
    base = _base(hz) or hz
    return f"{base / 1000:g}k"


def _rate_words(c: Check, g: Group, template: Mapping[str, str], **more: str) -> str:
    family = _family(g.sources[0])
    return template[g.why].format(
        lead=RATE_LEAD[c.hedged].format(out=rate_name(c.rate)), family=family,
        dsd=DSD_OFF.format(family=family) if c.mode == "sdm" and family == "48k" else "",
        above=rate_name(g.rate), modulator=g.name, refused=_names(g.refused, AND) if g.refused else "",
        engine=c.engine, **more)


def _rate_fix(c: Check, g: Group) -> str:
    if g.why == "family":
        family = _family(g.sources[0])
        return (RATE_FIX["dsd"].format(family=family) if c.mode == "sdm" and family == "48k"
                else RATE_FIX["family"])
    return RATE_FIX[g.why].format(above=rate_name(g.rate))


def _claim(c: Check, g: Group) -> str:
    """One group's sentence, as the screen and the notice say it."""
    if g.cause == "rate":
        return _rate_words(c, g, RATE_LINE, tracks=_names(g.sources, AND))
    if g.cause == "modulator":
        text = MODULATOR_LINE.format(modulator=g.name, rate=rate_name(c.rate), engine=c.engine,
                                     tracks=_names(g.sources, AND))
        return text + (MODULATOR_UNLESS if c.hedged else "") + END
    if g.why == "one":
        text = ONE_LINE.format(filter=g.name, engine=c.measured, tracks=_names(g.sources, AND))
    elif g.why in DOWNWARD:
        text = (DOWN_LINE if g.why == "down" else MAY_LINE).format(
            filter=g.name, ratio=g.ratio, engine=c.measured, out=rate_name(c.rate), tracks=_names(g.sources, AND))
    else:
        text = FILTER_LINE[g.ratio.split(" ")[0]].format(filter=g.name, ratio=g.ratio, out=rate_name(c.rate),
                                                         of=_names(g.sources, OR), tracks=_names(g.sources, AND))
    return text + (FILTER_UNLESS if c.hedged else "") + END


def _filter_fix(c: Check, why: str, hedged: bool) -> str:
    if why in DOWNWARD:
        return DOWN_FIX
    if why == "one":
        return ONE_FIX
    return FILTER_FIX.format(if_off=IF_OFF if hedged else "",
                             or_rate=OR_RATE.format(rate=rate_name(c.fix_rate)) if c.fix_rate else "")


def _standing(c: Check, unsaid: frozenset) -> List[Group]:
    """The check's findings but the rates a "may" names that are `unsaid`;
    a "may" left with no rate goes."""
    return [g for g in (g._replace(sources=tuple(s for s in g.sources if s not in unsaid)) if g.why == "may"
                        else g for g in c.groups) if g.sources]


def lines(c: Check, heard: frozenset = frozenset()) -> Dict[str, List[List[Dict[str, str]]]]:
    """The HQPlayer screen's phrases, each list under the row it names —
    {"filter": [...], "modulator": [...], "rate": [...]}; empty when there is nothing to
    say. A filter's claims come before their fixes, each fix once, and
    sinc-M's words after them; the tracks not checked are said
    after the last line. A "may" HQPlayer disproved (`heard`: the rates the
    HQPlayer backend heard it play at this setting) is not said."""
    out: Dict[str, List[List[Dict[str, str]]]] = {}
    groups = _standing(c, heard)
    for g in groups:
        out.setdefault(g.cause, []).append(wire([_claim(c, g)]))
    if "modulator" in out:
        out["modulator"].append(wire([MODULATOR_FIX]))
    for fix in dict.fromkeys(_filter_fix(c, g.why, c.hedged) for g in groups if g.cause == "filter"):
        out["filter"].append(wire([fix]))
    for fix in dict.fromkeys(_rate_fix(c, g) for g in groups if g.cause == "rate"):
        out["rate"].append(wire([fix]))
    for g in c.notes:
        out.setdefault("filter", []).append(wire([DOWN_NOTE.format(
            filter=g.name, ratio=g.ratio, out=rate_name(c.rate), tracks=_names(g.sources, AND),
            engine=c.measured)]))
    if out and (c.dsd or c.streamed):
        row = next(r for r in ("filter", "modulator", "rate") if r in out)
        out[row].append(wire([NOT_CHECKED[(c.dsd, c.streamed)]]))
    return out


def notice(c: Check, unsaid: frozenset = frozenset()) -> Optional[Dict[str, Any]]:
    """The notice's words, served by the HQPlayer backend while the slot
    HQPlayer reads plays or is paused: its title and the claims, the
    modulator's first; the fix is on the screen its Why? opens. A "may" of a
    rate `unsaid` is not said — one HQPlayer was heard playing at this
    setting, or the rate of the slot playing once its take has played past
    its first second, heard or not (the HQPlayer backend's). A queue whose
    every finding left is an "up" filter not tried may not play, the others
    cannot. None when there is nothing to say."""
    groups = _standing(c, unsaid)
    if not groups:
        return None
    # the fixed rate's findings title it where there are any (the adaptive
    # output rate's are said after them, under their own lead)
    fixed = [g for g in groups if g.cause != "rate"]
    title = (NOTICE_TITLE_RATE if not fixed
             else NOTICE_TITLE_MAY if all(g.why == "may" for g in fixed) else NOTICE_TITLE)
    return {"title": wire([title.format(out=rate_name(c.rate))]),
            "text": [wire([_claim(c, g)]) for g in groups]}


def _speaking(c: Check, line: Optional[str]) -> Check:
    """The check a stop's words are said from: HQPlayer's "No suitable output
    rate" says its adaptive output rate was on, so the adaptive output
    rate's groups alone, unhedged — none, where the check names no such
    cause (a settings.xml read "not checked", stale or unknown): HQPlayer's
    line then speaks alone, never a fixed rate's words it contradicts.
    Another line of HQPlayer's, the adaptive output rate not known: that
    rule's groups go — judged as checked (stopped), they are no claim — and
    the fixed rate's, or the line, speak."""
    if line and line.startswith(NO_RATE):
        return c._replace(groups=tuple(g for g in c.groups if g.cause == "rate"), hedged=False)
    if line and c.hedged:
        return c._replace(groups=tuple(g for g in c.groups if g.cause != "rate"))
    return c


def verdict_cause(c: Check, line: Optional[str]) -> str:
    """The setting `verdict`'s words name, as the picker a "HQPlayer
    settings" action opens (app-shell.js HQP_PICKER_FOR): "filter",
    "modulator", "rate" — or "line", HQPlayer's line alone."""
    no_rate_said = bool(line and line.startswith(NO_RATE))
    if c.hedged and not line:
        # Each way out under its "if" (_either_way): the first, the adaptive
        # output rate's, names the picker
        own = next((g for g in c.groups if g.cause == "rate"), None)
        if own is not None or c.top:
            return "modulator" if own is not None and own.why == "modulator" else "rate"
    c = _speaking(c, line)
    if not c.groups:
        # HQPlayer's no-rate line alone still names the output rate
        return "rate" if no_rate_said else "line"
    g = c.groups[0]
    return "modulator" if g.cause == "rate" and g.why == "modulator" else g.cause


def verdict(c: Check, source: Optional[int], line: Optional[str],
            dsd: Optional[int] = None) -> Optional[Dict[str, str]]:
    """The words of `rate_refused` for an attempt that never moved and
    stopped (playback.hqp_diagnostics): the rule's cause over its one source,
    with HQPlayer's log line when it was read, or that line alone; None with
    neither. Nothing is hedged: the stop is the evidence, so an "up" filter
    not tried is said as one measured stopping. `dsd`: a DSD track's own
    rate, `source` then the PCM rate HQPlayer's log named it converted the
    track to. HQPlayer's "No suitable output rate" lets the adaptive output
    rate's cause speak alone (_speaking). With no line and the adaptive
    output rate not known, each way out is said under its "if"
    (_either_way), and a fixed rate's fix alone is hedged as the screen's."""
    unknown = c.hedged and not line
    if unknown and not dsd:
        either = _either_way(c, source)
        if either is not None:
            return either
    c = _speaking(c, line)._replace(hedged=False)
    if not c.groups:
        if not line:
            return None
        return {"title": VERDICT_TITLE, "sentence": VERDICT_LINE.format(line=line),
                "next": RATE_FIX["family"] if line.startswith(NO_RATE)
                else LINE_FIX["sdm" if c.mode == "sdm" else "pcm"]}
    g = c.groups[0]
    if g.cause == "rate":
        # a DSD file whose tags give no DSD rate (WavPack's) is named DSD alone
        dsd_name = rate_name(dsd) if dsd else ""
        # a DSD track by its own name: the family judged is its converted rate's
        sentence = _rate_words(c, g, VERDICT_RATE, source=(dsd_name if dsd_name.startswith("DSD") else "DSD")
                               if dsd else rate_name(source))
        nxt = _rate_fix(c, g)
    else:
        sentence, nxt = _fixed_words(c, g, source, dsd, unknown)
    return {"title": VERDICT_TITLE, "sentence": sentence + (VERDICT_LOG.format(line=line) if line else ""),
            "next": nxt}


def _fixed_words(c: Check, g: Group, source: int, dsd: Optional[int], hedged: bool) -> Tuple[str, str]:
    """A stop's sentence and fix for a fixed rate's finding — the
    modulator's or the filter's; `hedged`: the filter's fix as the screen
    hedges it, the adaptive output rate not known."""
    if g.cause == "modulator":
        return (VERDICT_MODULATOR.format(modulator=g.name, rate=rate_name(c.rate), engine=c.engine,
                                         source=rate_name(source)), MODULATOR_FIX)
    if g.why == "one":
        return VERDICT_ONE.format(filter=g.name, engine=c.measured, source=rate_name(source)), ONE_FIX
    dsd_name = rate_name(dsd) if dsd else ""
    of = (STAGE.format(stage=rate_name(source), dsd=dsd_name if dsd_name.startswith("DSD") else "DSD") if dsd
          else rate_name(source))
    sentence = VERDICT_FILTER["down" if g.why in DOWNWARD else g.ratio.split(" ")[0]].format(
        filter=g.name, ratio=g.ratio, out=rate_name(c.rate), of=of)
    if g.why in DOWNWARD:
        return sentence, VERDICT_DOWN_FIX.format(rates=(STAGE_RATES if dsd else OWN_RATES).format(
            rate=rate_name(source)))
    return sentence, _filter_fix(c, g.why, hedged)


def _either_way(c: Check, source: int) -> Optional[Dict[str, str]]:
    """A stop's words where HQPlayer's log said nothing and its adaptive
    output rate is not known (stopped): the fixed rate's finding, else that
    the chosen rate is of another family; the adaptive rule's finding under
    its "if"; then the way out if HQPlayer picks the rate itself — the
    finding's, or the slot's family's highest rate (`top`) — and the way out
    if it does not: the fixed rate's fix (for a ratio class, a filter
    HQPlayer describes as Any — never the adaptive output rate turned on,
    which at the chosen rate is the stop the first "if" names; for an "up"
    filter under the source, one without "up"), or, with no finding of its
    own, HQPlayer's log. None where there is no rate to pick and no
    adaptive finding: the fixed rate's finding alone (verdict)."""
    fixed = next((g for g in c.groups if g.cause != "rate"), None)
    own = next((g for g in c.groups if g.cause == "rate"), None)
    if own is None and c.top is None:
        return None
    if fixed is not None:
        sentence, fix = _fixed_words(c, fixed, source, None, False)
        if fixed.cause == "filter" and fixed.why in DOWNWARD:
            other = IF_NOT_DOWN.format(rates=OWN_RATES.format(rate=rate_name(source)))
        elif fixed.cause == "filter" and fixed.why != "one":
            other = IF_NOT_ANY.format(or_rate=OR_RATE.format(rate=rate_name(c.fix_rate)) if c.fix_rate else "")
        else:
            other = IF_NOT.format(fix=fix[0].lower() + fix[1:])
    else:
        sentence = (VERDICT_CROSS.format(out=rate_name(c.rate), family=_family(source), source=rate_name(source))
                    if not same_family(c.rate, source) else VERDICT_STOPPED.format(source=rate_name(source)))
        other = IF_NOT_LOG
    if own is None:
        way = IF_PICKS["ceiling"].format(above=rate_name(c.top))
    else:
        sentence += " " + _rate_words(c, own, VERDICT_RATE_IF)
        family = _family(own.sources[0])
        way = (IF_PICKS["dsd"].format(family=family) if own.why == "family" and c.mode == "sdm" and family == "48k"
               else IF_PICKS[own.why].format(above=rate_name(own.rate)))
    return {"title": VERDICT_TITLE, "sentence": sentence, "next": way + " " + other}
