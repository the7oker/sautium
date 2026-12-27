"""
AB-1's choices that need no HQPlayer: who is compared, in what order, and
when a sitting stops (sautium-private AB-1-DESIGN §1.1, §4, §14.3–§14.6,
§15–§16). playback.hqp_ab plays what these decide.

**Who is compared.** A filter HQPlayer lists now, that this host keeps up
with at the track's rates (hqp_load class ok or tight, the picker's own
verdict — a dropout is "no" in both) or that has no mark of this build at
the track's key and is read by the warm-up's speed play before it plays
(AB-4, the owner 2026-12-09: "no filter dropped on a guess" — `owed`; no
prior leaves one out where a play can read it; where none can, a prior
measured as a mark is admits it, hqp_load.priors), whose ratio class
reaches the output rate, and — in the
chain, which waits for the atlas (Q1) — that the atlas measured in the
track's context; an identical group is heard once, by its fastest member
here, and never the champion's own. Each one left out is counted with its
reason. Filters only, in PCM and in SDM mode (§14.6).

**Find my filter: contrast first, then finer.** Three independent axes of
a filter in the context (§14.4, checked on the atlas's data in the record):
the phase type, where it cuts (the −3 dB point over the source's Nyquist)
and how long it rings (pre + post ringing at −100 dB, in source samples),
each normalised over the candidates by rank. A probe on an axis is the
candidate farthest from the champion on it and nearest on the others; the
answers move a bracket per axis — "better" moves the champion to the probe
and closes the side it left, "worse" closes the far side, "no difference"
closes the axis for this sitting — and the next probe on that axis halves
the distance to the farthest candidate still open. The first axis is the
one with the largest contrast open. Earlier sittings' answers only ORDER
the search (hint, AB-4 item 1 — the owner: an earlier "no difference" is
no reason to block testing): an axis heard as "no difference" before goes
last, one pointed somewhere opens inside its bracket, and a filter picked
as better in any build is heard first. "Keep listening" (Chain.more) opens
the closed axes again for the sitting. Places are normalised over every
filter the atlas measured (`universe`), so a filter tried later has one.
This is an order of questions: nothing here is shown, and nothing sorts a
list by it.

**The pool follows the answers** (AB-3 Q15, the owner 2026-12-08: "If there
are pauses between listening, a person forgets how the previous one
sounded"). Every filter a sitting plays is warmed up first (§2.3): up front
the probes its answer tree reaches first, breadth-first, at most POOL_MAX
(pool), and after each answer the ones the tree reaches next from where the
answers left it (pool again, AHEAD steps deep) — warmed between two steps,
never inside one. The search runs on every candidate.

**The chain** (§1.1, blind since AB-5, the owner 2026-12-10): every step
plays two fragments back to back (unaligned since 2026-12-08: each as soon
as HQPlayer can) — the one to beat and a probe, as A and B in an order
drawn per step, balanced over the sitting's steps in blocks of two (the one
to beat first once a block: listeners lean to the second heard). The
answer names a side; the chain reads it by who played there. A probe
preferred becomes the one to beat at once, and nothing says so: what the
sitting leaves him on is his own filter, and its end offers the winner.
"No difference" keeps the faster one when it is more than 10 % faster
(Q13). After an answer for the one to beat, the same two play once more,
their order drawn afresh (check_step) — the focus check, with a known
answer: the same filter again passes; anything else sets the answers since
the last passed check aside, a change of the one to beat among them undone,
and ends the sitting ("Time for a break"). CHAIN_STEPS probes a sitting
(Q5).

**Two filters, blind** (§14.3): their current filter against one they chose,
in blocks of two rounds, each side first once a block in a drawn order;
stopped by two "no difference", a clear preference (a flat Beta prior,
P(p > ½) ≥ PAIR_SURE) or PAIR_CAP rounds heard. A round whose pauses came
out uneven (AB-3 Q12) is answered and kept uncounted: the stops read the
counted ones, and its order goes back to the head of its block.
"""

import math
import random
from dataclasses import dataclass, field, replace
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

AXES = ("phase", "cutoff", "ringing")
# Where the ringing sits, as a position on the phase axis: linear rings both
# sides, intermediate between, minimum after only
PHASE_AT = {"linear": 0.0, "intermediate": 0.5, "minimum": 1.0}
CHAIN_STEPS = 6                   # Q5
POOL_MAX = 10
# How deep the tree is warmed ahead after each answer: the next step's probe
# and the probes of its three answers (Q15)
AHEAD = 2
CHEAPER_BY = 1.10                 # Q13: "no difference" keeps one more than 10 % faster
COSTLY_UNDER = 0.5                # Q14: a probe under half the champion's speed …
PAIR_CAP = 10
PAIR_SAME_STOP = 2
PAIR_SURE = 0.95
# How much a probe's distance on the other axes weighs against its contrast
# on its own: "farthest on it, nearest on the others"
OTHERS_WEIGHT = 0.5

# The sitting's timing (§15.1, §16)
# The cut's lead (its mark) before the music; the pause holds at its start.
# 0.5 s since AB-3's lab evening (2026-12-08): 72 of 72 pauses held there
# (PCM 1x, PCM 16x, SDM; engine 6.4.2), every mark read; P ~0.45 s shorter
LEAD_MIN_S = 0.5
MARGIN_S = 0.5
TOLERANCE_S = {"pcm": 0.15, "sdm": 0.3}       # Q10, Q18
LONG_SILENCE_S = 5.0              # §14's W20 from here
# A candidate whose warm-up start (Play to its first frame, the build in it)
# is longer leaves the sitting (B-131, the owner 2026-11-22): above every
# build within a rate family in the development machine's HQPlayer log
# (1 399 of 1 407 ≤ 1 s, all ≤ 10 s); the person's own filter is excepted — it defines the sitting
START_MAX_S = 10.0
# A candidate whose silence beside the person's filter, read from the
# warm-up (`need`), is longer leaves the sitting, either form (the design
# session's word of 2026-12-09, AB-3 § 0.19, from the owner's own: a
# listener forgets across a long silence): at PCM 1x sinc-M's output delay
# of 36.7 s made the pair's P 40–77 s. Their own is excepted, as above
SILENCE_MAX_S = 10.0


# -- who is compared ----------------------------------------------------------------

@dataclass(frozen=True)
class Filter:
    """One of HQPlayer's filters as a sitting sees it."""
    name: str
    order: int                         # its place in HQPlayer's list
    speed: Optional[float] = None      # how much faster than real time here (hqp_load)
    klass: Optional[str] = None        # 'ok' | 'tight' | 'no'; None: not measured here
    reaches: bool = True               # its ratio class converts the source to the output rate
    group: Optional[str] = None        # the atlas's identical group
    at: Optional[Mapping[str, float]] = None   # axis → value; None: not measured in the context
    # Asked by a benchmark and answered with no speed: 'refused' | 'unstarted'
    # | 'slow_start' | 'too_heavy' (hqp_load.headroom's `refused`), or
    # 'heavy_before' — one of the last two at a prior's key (hqp_load.priors'
    # `heavy`); 'slow_before' — where no speed play can read it, a prior
    # measured too slow or dropping out at its key; None: not asked, or
    # measured
    asked: Optional[str] = None
    # Never asked, a neighbour on its ladder answering for it: that rate (Hz)
    implied_from: Optional[int] = None
    # No mark at the track's key (klass None): its prior's (hqp_load.priors:
    # the twin key's, an earlier build's) — the speed it predicts here (the
    # twin's by the load's ratio), and 'ok' when that keeps up, 'slow' when
    # not or it dropped out there; a choice of what to play, never shown
    prior_speed: Optional[float] = None
    prior: Optional[str] = None

    # No mark of this build at the track's key, and a speed play reads it
    # before it plays (AB-4: the play decides, never a prior)
    owed: bool = False
    # Its mark here dropped out (hqp_load: a dropout is class 'no' — "drops out")
    dropout: bool = False

    @property
    def runs(self) -> bool:
        return (self.klass in ("ok", "tight")
                or (self.klass is None and (self.owed or self.prior == "ok")))


# The reasons a filter is left out, in the order a tie between them goes
# (dominant)
REASONS = ("not_measured_here", "slow_before", "too_slow", "drops_out", "warm_slow", "rate", "not_in_atlas",
           "heavy_before",
           "too_heavy", "slow_start", "long_start", "refused", "refused_now", "long_pause", "unstarted", "unread", "identical", "other_rate", "late",
           "listed")
# The reasons a speed play may take back ("Try it", AB-4): a speed moves with
# the host's state; a refusal, the rate arithmetic, the atlas and a start
# HQPlayer answered at this build and key do not. A heavy start at a prior's
# key keeps a filter out of what the sitting plays on its own (AB-3, a Pi's
# memory), never out of his deliberate try (the design session, 2026-12-09)
TRYABLE = frozenset({"not_measured_here", "slow_before", "too_slow", "drops_out", "warm_slow", "unread",
                     "unstarted", "heavy_before"})


@dataclass
class Screened:
    candidates: List[Filter]
    # reason → the names it left out, in HQPlayer's order
    left_out: Dict[str, List[str]] = field(default_factory=dict)

    def leave(self, reason: str, name: str) -> None:
        self.left_out.setdefault(reason, []).append(name)

    def dominant(self) -> Optional[str]:
        """The reason that left out the most filters, ties in REASONS's
        order; None when none was left out."""
        if not self.left_out:
            return None
        order = {r: i for i, r in enumerate(REASONS)}
        return min(self.left_out, key=lambda r: (-len(self.left_out[r]), order.get(r, len(order))))


def _num(x: Any) -> Optional[float]:
    if isinstance(x, dict):
        x = x.get("v")
    return None if x is None else float(x)


def axes_of(context: Optional[Mapping[str, Any]], fs_in: int) -> Optional[Dict[str, float]]:
    """The three axes of a filter from its atlas context (the app subset's
    fields); None for a context the atlas holds no readings of."""
    if not context or "void" in context or context.get("phase") not in PHASE_AT:
        return None
    f3 = _num(context.get("f_3db_khz"))
    pre, post = _num(context.get("pre_ring_ms_100")), _num(context.get("post_ring_ms_100"))
    if f3 is None or pre is None or post is None:
        return None
    return {"phase": PHASE_AT[context["phase"]], "cutoff": f3 * 1000 / (fs_in / 2),
            "ringing": (pre + post) * fs_in / 1000}


def screen(filters: Sequence[Filter], champion: Filter, *, atlas: bool) -> Screened:
    """The chain's candidates (§4.1): listed, measured here and keeping up,
    reaching the rate, and with the atlas measured in the context; one of
    each identical group, its fastest, never the champion's group."""
    out = Screened([])
    eligible: List[Filter] = []
    for f in sorted(filters, key=lambda f: f.order):
        if f.name == champion.name:
            continue
        why = _refusal(f, atlas)
        if why is None and atlas and f.group is not None and f.group == champion.group:
            why = "identical"
        if why is None:
            eligible.append(f)
        else:
            out.leave(why, f.name)
    best: Dict[str, Filter] = {}

    def fast(f: Filter) -> Tuple[bool, float]:
        # a member measured here before one a prior admits
        return (f.speed is not None, f.speed if f.speed is not None else f.prior_speed or 0.0)
    for f in eligible:
        if atlas and f.group is not None and (f.group not in best or fast(f) > fast(best[f.group])):
            best[f.group] = f
    for f in eligible:
        if atlas and f.group is not None and best[f.group] is not f:
            out.leave("identical", f.name)
        else:
            out.candidates.append(f)
    order = {f.name: f.order for f in filters}
    for names in out.left_out.values():
        names.sort(key=lambda n: order.get(n, 0))
    return out


def seconds(filters: Sequence[Filter], champion: Filter, *, atlas: bool) -> Screened:
    """The pair's list "Against yours" (§14.3): what this host keeps up with
    at the track's rates, A–Z; with the atlas, an identical output to theirs
    left out."""
    out = Screened([])
    for f in sorted(filters, key=lambda f: f.name.casefold()):
        if f.name == champion.name:
            continue
        why = _refusal(f, atlas=False)
        if why is None and atlas and f.group is not None and f.group == champion.group:
            why = "identical"
        if why is None:
            out.candidates.append(f)
        else:
            out.leave(why, f.name)
    return out


def _refusal(f: Filter, atlas: bool) -> Optional[str]:
    if f.asked is not None and f.klass is not None:
        # an answer kept beside a measured speed: its start's (a start over
        # the build limit, one that ended HQPlayer), which no speed answers
        return f.asked
    if f.klass is None and not f.runs:
        return f.asked or "not_measured_here"
    if not f.runs:
        return "drops_out" if f.dropout else "too_slow"
    if not f.reaches:
        return "rate"
    if atlas and f.at is None:
        return "not_in_atlas"
    return None


# -- Find my filter: the search ---------------------------------------------------------

def normalised(filters: Iterable[Filter]) -> Dict[str, Dict[str, float]]:
    """Each filter's place on each axis, 0…1: the phase by its type, the
    other two by rank among these filters (the ringing spans three orders
    of magnitude; a rank keeps one long filter from flattening the rest)."""
    fs = [f for f in filters if f.at is not None]
    out: Dict[str, Dict[str, float]] = {f.name: {"phase": f.at["phase"]} for f in fs}
    for axis in ("cutoff", "ringing"):
        values = sorted({f.at[axis] for f in fs})
        span = max(len(values) - 1, 1)
        place = {v: i / span for i, v in enumerate(values)}
        for f in fs:
            out[f.name][axis] = place[f.at[axis]]
    return out


@dataclass
class Bracket:
    lo: float = -math.inf             # open below this
    hi: float = math.inf              # open above this
    closed: bool = False
    probed: bool = False


@dataclass
class Probe:
    name: str
    axis: str


# An axis's place in the order its earlier answers give it (AB-4, hints):
# one they moved comes first, one never asked next, one heard as no
# difference last — never closed by them
POINTED, UNASKED, SAME_BEFORE = 0, 1, 2


class Search:
    """The brackets of one sitting over a pool of candidates, and the
    champion they are read around. `universe`: every filter the places are
    read over (the candidates and the champion when None) — a filter tried
    later (AB-4, "Try it") joins the pool without moving anyone's place."""

    def __init__(self, candidates: Sequence[Filter], champion: Filter,
                 universe: Optional[Sequence[Filter]] = None):
        self.by_name = {f.name: f for f in (*(universe or ()), *candidates, champion)}
        self.pool = [f.name for f in candidates]
        self.place = normalised(self.by_name.values())
        self.champion = champion.name
        self.brackets = {a: Bracket() for a in AXES}
        self.axis: Optional[str] = None
        self.heard: set = set()
        # What the context's earlier answers say (hint): each axis's order,
        # and the side of it they left open — where its first probe is sought
        self.rank: Dict[str, int] = {a: UNASKED for a in AXES}
        self.within: Dict[str, Tuple[float, float]] = {}
        # Heard first, before the axes' order (AB-4, item 3): a filter picked
        # as better in an earlier sitting of the context, the newest first,
        # and one the person asked to try
        self.first: List[str] = []

    def copy(self, pool: Optional[Sequence[str]] = None) -> "Search":
        s = Search.__new__(Search)
        s.by_name, s.place, s.champion, s.axis = self.by_name, self.place, self.champion, self.axis
        s.pool = list(self.pool if pool is None else pool)
        s.brackets = {a: replace(b) for a, b in self.brackets.items()}
        s.heard = set(self.heard)
        s.rank, s.within, s.first = self.rank, self.within, list(self.first)
        return s

    def add(self, f: Filter, *, first: bool = False) -> None:
        """A filter into the pool (tried by the person: heard first)."""
        self.by_name[f.name] = f
        if f.name not in self.pool:
            self.pool.append(f.name)
        if f.name not in self.place and f.at is not None:
            self.place = normalised(self.by_name.values())
        if first and f.name not in self.first:
            self.first.insert(0, f.name)

    def reopen(self) -> None:
        """"Keep listening": every axis this sitting closed is open again,
        its bracket kept."""
        for b in self.brackets.values():
            b.closed = False
        self.axis = None

    def reachable(self) -> List[str]:
        """The filters an open axis can still reach: what "Keep listening"
        hears, asked of a reopened copy."""
        return list(dict.fromkeys(n for a in AXES for n in self._open(a)))

    def _hearable(self, n: str) -> bool:
        champ_group = self.by_name[self.champion].group
        return (n in self.pool and n not in self.heard and n != self.champion and n in self.place
                and (champ_group is None or self.by_name[n].group != champ_group))

    def _open(self, axis: str) -> List[str]:
        b = self.brackets[axis]
        here = self.place.get(self.champion)
        if b.closed or here is None:
            return []
        return [n for n in self.pool
                if self._hearable(n)
                and b.lo < self.place[n][axis] < b.hi and self.place[n][axis] != here[axis]]

    def _others(self, name: str, axis: str) -> float:
        here = self.place[self.champion]
        return sum(abs(self.place[name][a] - here[a]) for a in AXES if a != axis)

    def _contrast(self, axis: str) -> float:
        here = self.place[self.champion][axis]
        return max((abs(self.place[n][axis] - here) for n in self._open(axis)), default=0.0)

    def _pick(self, axis: str) -> Optional[str]:
        open_ = self._open(axis)
        if not open_:
            return None
        here = self.place[self.champion][axis]
        order = {n: self.by_name[n].order for n in open_}
        if not self.brackets[axis].probed:
            # The side the earlier answers left open first, when it holds one
            lo, hi = self.within.get(axis, (-math.inf, math.inf))
            open_ = [n for n in open_ if lo < self.place[n][axis] < hi] or open_
            return max(open_, key=lambda n: (abs(self.place[n][axis] - here)
                                             - OTHERS_WEIGHT * self._others(n, axis), -order[n]))
        # Half the way to the farthest one still open, on its side
        far = max(open_, key=lambda n: (abs(self.place[n][axis] - here), -order[n]))
        side = 1 if self.place[far][axis] > here else -1
        want = abs(self.place[far][axis] - here) / 2
        same_side = [n for n in open_ if (self.place[n][axis] - here) * side > 0]
        return min(same_side, key=lambda n: (abs(abs(self.place[n][axis] - here) - want)
                                             + OTHERS_WEIGHT * self._others(n, axis), order[n]))

    def _first(self) -> Optional[Probe]:
        """A filter heard first (`first`), probing the open axis it is
        farthest from the champion on; one heard, or no longer hearable,
        leaves the list."""
        here = self.place[self.champion]
        while self.first:
            n = self.first[0]
            if self._hearable(n):
                axes = [a for a in AXES if not self.brackets[a].closed
                        and self.place[n][a] != here[a]]
                if axes:
                    return Probe(n, max(axes, key=lambda a: (abs(self.place[n][a] - here[a]),
                                                             -AXES.index(a))))
            self.first.pop(0)
        return None

    def next_probe(self) -> Optional[Probe]:
        """The next candidate to hear and the axis it probes; None when no
        axis has one open."""
        if self.champion not in self.place:
            return None
        first = self._first()
        if first is not None:
            return first
        if self.axis is not None and not self.brackets[self.axis].closed:
            name = self._pick(self.axis)
            if name is not None:
                return Probe(name, self.axis)
            self.brackets[self.axis].closed = True
        ranked = sorted((a for a in AXES if self._open(a)),
                        key=lambda a: (self.rank[a], -self._contrast(a), AXES.index(a)))
        if not ranked:
            return None
        self.axis = ranked[0]
        return Probe(self._pick(self.axis), self.axis)

    def record(self, axis: str, ref: str, probe: str, outcome: str, *, champion: str) -> None:
        """A duel on `axis`: `probe` heard after `ref`, answered 'better',
        'worse' or 'same'; `champion` the champion after it."""
        self.heard.add(probe)
        b = self.brackets[axis]
        b.probed = True
        if ref not in self.place or probe not in self.place:
            self.champion = champion
            return
        r, v = self.place[ref][axis], self.place[probe][axis]
        if outcome == "same":
            b.closed = True
        elif outcome == "worse":
            if v > r:
                b.hi = min(b.hi, v)
            else:
                b.lo = max(b.lo, v)
        elif v > r:
            b.lo = max(b.lo, r)
        else:
            b.hi = min(b.hi, r)
        self.champion = champion


def hint(search: Search, duels: Iterable[Mapping[str, Any]],
         winners: Sequence[str] = ()) -> Search:
    """The context's earlier sittings inform, never block (AB-4, the owner
    2026-12-09: "an earlier 'no difference' is no reason to block testing"):
    their counted duels with an axis, replayed in the order they were
    answered, ORDER this sitting's search — an axis they moved first, its
    first probe sought on the side they left open; an axis heard as no
    difference last, open all the same — and `winners`, the filters picked
    as better there (newest first, an earlier build's included: a hint,
    never a duel of this one), are heard first. The sitting's own brackets
    start open. A name no longer a candidate moves nothing."""
    past = search.copy()
    for d in duels:
        if d.get("axis") is None or d.get("check_step") or not d.get("counted", True):
            continue
        outcome = {"second": "better", "first": "worse", "same": "same"}[d["answer"]]
        past.record(d["axis"], d["first_name"], d["second_name"], outcome, champion=search.champion)
    search.rank = {a: (SAME_BEFORE if b.closed else POINTED if b.probed else UNASKED)
                   for a, b in past.brackets.items()}
    search.within = {a: (b.lo, b.hi) for a, b in past.brackets.items() if b.probed and not b.closed}
    search.first = [n for n in dict.fromkeys(winners) if n != search.champion]
    return search


def pool(search: Search, *, steps: int = CHAIN_STEPS, limit: Optional[int] = None) -> List[str]:
    """The filters the chain's answers reach first, breadth-first over the
    three answers to each probe, at most `limit` (POOL_MAX) — what the
    warm-up plays."""
    limit = POOL_MAX if limit is None else limit
    out: List[str] = []
    level = [search.copy()]
    for _ in range(steps):
        nxt = []
        for s in level:
            probe = s.copy().next_probe()
            if probe is None:
                continue
            if probe.name not in out:
                out.append(probe.name)
                if len(out) >= limit:
                    return out
            for outcome in ("better", "worse", "same"):
                child = s.copy()
                p = child.next_probe()
                child.record(p.axis, child.champion, p.name, outcome,
                             champion=p.name if outcome == "better" else child.champion)
                nxt.append(child)
        level = nxt
    return out


# -- the chain ----------------------------------------------------------------------------

@dataclass
class Duel:
    """The chain's: `first` the one to beat, `second` the candidate, whatever
    the order heard (`second_first`: the candidate played first, as "A" —
    AB-5); the pair's: the order heard."""
    n: int
    first: str
    second: str
    answer: str                      # 'first' | 'second' | 'same', by name
    axis: Optional[str] = None
    check: bool = False
    counted: bool = True
    swapped: Optional[bool] = None
    second_first: bool = False


@dataclass
class Step:
    kind: str                        # 'next' | 'check'
    plays: List[str]                 # in the order heard: A, then B
    ref: str                         # the one to beat
    name: str                        # the candidate
    probe: Optional[Probe] = None    # None: the check's repeat


class Chain:
    """The optician's chain over a search, blind (AB-5). The engine asks
    `step()`, plays it in its order, and hands the side tapped to
    `outcome()` and that to `answer()`. `champion` is the one to beat now;
    `start` their own filter, which the sitting leaves them on whatever was
    answered — the winner is offered at its end (`winner`)."""

    def __init__(self, search: Search, champion: Filter, *, steps: int = CHAIN_STEPS,
                 rng: Optional[random.Random] = None):
        self.search = search
        self.rng = rng or random.Random()
        self.start = champion.name
        self.champion = champion.name
        self.checked = champion.name          # the one to beat at the last passed check
        self.since_check: List[int] = []      # duel numbers since that check
        self.duels: List[Duel] = []
        self.steps_left = steps
        # Why it ended "done": 'probes' (none left to hear — every axis
        # closed) or 'steps' (the budget spent); only the first offers more
        self.out_of: Optional[str] = None
        self.pending: Optional[Step] = None
        self.ended: Optional[str] = None      # 'done' | 'break' | 'stopped'
        # The candidate just heard as worse: the check plays the two again
        self._rejected: Optional[str] = None
        # Whether the one to beat plays first, for the steps to come: blocks
        # of two, each order once, drawn
        self._block: List[bool] = []

    def speed(self, name: str) -> Optional[float]:
        return self.search.by_name[name].speed

    def costly(self, name: str) -> bool:
        """§5.2, said at the end (AB-5): `name` costs clearly more here than
        their own — near real time, or under half their speed (Q14)."""
        f, own = self.search.by_name[name], self.search.by_name[self.start]
        return f.klass == "tight" or (f.speed is not None and own.speed is not None
                                      and f.speed < COSTLY_UNDER * own.speed)

    def _ordered(self, ref: str, name: str, ref_first: bool) -> List[str]:
        return [ref, name] if ref_first else [name, ref]

    def step(self) -> Optional[Step]:
        if self.ended is not None:
            return None
        if self.pending is not None:
            return self.pending
        if self._rejected is not None:
            # Drawn afresh, outside the blocks: a forced swap could be
            # answered without listening by whoever notices the repeat
            self.pending = Step("check", self._ordered(self.champion, self._rejected,
                                                       self.rng.random() < 0.5),
                                self.champion, self._rejected)
            return self.pending
        if self.steps_left <= 0:
            self.ended, self.out_of = "done", "steps"
            return None
        probe = self.search.next_probe()
        if probe is None:
            self.ended, self.out_of = "done", "probes"
            return None
        if not self._block:
            self._block = [True, False]
            self.rng.shuffle(self._block)
        self.pending = Step("next", self._ordered(self.champion, probe.name, self._block.pop(0)),
                            self.champion, probe.name, probe)
        return self.pending

    def outcome(self, side: str) -> str:
        """The side tapped — 'a' (heard first), 'b' or 'same' — as the
        candidate's outcome: 'better', 'worse' or 'same'."""
        if side == "same":
            return "same"
        step = self.pending
        return "better" if step.plays[0 if side == "a" else 1] == step.name else "worse"

    def _duel(self, step: Step, outcome: str, **kw) -> Duel:
        d = Duel(len(self.duels) + 1, step.ref, step.name, _ANSWER[outcome],
                 second_first=step.plays[0] == step.name, **kw)
        self.duels.append(d)
        self.since_check.append(d.n)
        return d

    def answer(self, outcome: str) -> Duel:
        """`outcome` — 'better', 'worse' or 'same' — of the candidate in the
        step played."""
        step, self.pending = self.pending, None
        if step.kind == "check":
            d = self._duel(step, outcome, check=True)
            self._rejected = None
            if outcome == "worse":
                self.checked, self.since_check = self.champion, []
            else:
                for x in self.duels:
                    if x.n in self.since_check:
                        x.counted = False
                self.champion = self.checked
                self.ended = "break"
            return d
        probe = step.probe
        self.steps_left -= 1
        d = self._duel(step, outcome, axis=probe.axis)
        if outcome == "better":
            d.swapped = True
            self.search.record(probe.axis, step.ref, probe.name, "better", champion=probe.name)
            self.champion = probe.name
        elif outcome == "same":
            a, b = self.speed(probe.name), self.speed(self.champion)
            d.swapped = a is not None and b is not None and a > CHEAPER_BY * b
            self.search.record(probe.axis, step.ref, probe.name, "same",
                               champion=probe.name if d.swapped else self.champion)
            if d.swapped:
                self.champion = probe.name
        else:
            self._rejected = probe.name
            self.search.record(probe.axis, step.ref, probe.name, "worse", champion=self.champion)
        return d

    def winner(self) -> Optional[str]:
        """The one to beat at the end where it is not their own filter: what
        the end offers (AB-5) — by the duels still counted."""
        return self.champion if self.champion != self.start else None

    def only_same(self) -> bool:
        """Their filter replaced by "no difference" alone (AB-4, item 4):
        the end says the winner is lighter, not preferred. Read off the
        duels still counted: a pick a failed check set aside is none
        (review round 2)."""
        return self.champion != self.start and not any(
            d.counted and not d.check and d.swapped and d.answer == _ANSWER["better"] for d in self.duels)

    def more(self) -> bool:
        """"Keep listening" after the axes closed before the steps ran out
        (the design session, 2026-12-09): every axis open again, a full
        round of steps; False when no candidate is left to hear even so."""
        if not self.can_more():
            return False
        self.search.reopen()
        self.ended = self.out_of = None
        self.steps_left = CHAIN_STEPS
        return True

    def can_more(self) -> bool:
        """Every axis closed with steps still to take (review round 1: never
        after the steps ran out) and a filter left that reopening reaches."""
        if self.ended != "done" or self.out_of != "probes":
            return False
        trial = self.search.copy()
        trial.reopen()
        return trial.next_probe() is not None

    def stop(self) -> None:
        """Stop tapped: a step still owed its answer is not counted."""
        self.pending = None
        self.ended = self.ended or "stopped"


_ANSWER = {"better": "second", "worse": "first", "same": "same"}


# -- two filters, blind ------------------------------------------------------------------

def sure(k: int, m: int) -> float:
    """P(p > ½) under a flat Beta prior after `k` picks of one side and `m`
    of the other: Beta(k+1, m+1) ≤ ½ is Bin(k+m+1, ½) ≥ k+1."""
    n = k + m + 1
    return sum(math.comb(n, i) for i in range(k + 1)) / 2 ** n


class Pair:
    """Their filter (`yours`) against one they chose (`other`)."""

    def __init__(self, yours: str, other: str, rng: Optional[random.Random] = None,
                 *, cap: int = PAIR_CAP):
        self.yours, self.other = yours, other
        self.rng = rng or random.Random()
        self.cap = cap
        self.block: List[Tuple[str, str]] = []
        self.duels: List[Duel] = []
        self.pending: Optional[Tuple[str, str]] = None
        self.ended: Optional[str] = None
        self.why: Optional[str] = None          # 'same' | 'clear' | 'cap'

    def order(self) -> Optional[Tuple[str, str]]:
        """The next round's order of hearing."""
        if self.ended is not None:
            return None
        if self.pending is None:
            if not self.block:
                self.block = [(self.yours, self.other), (self.other, self.yours)]
                self.rng.shuffle(self.block)
            self.pending = self.block.pop(0)
        return self.pending

    def answer(self, answer: str, counted: bool = True) -> Duel:
        """'first' | 'second' | 'same' — which of the two heard they preferred;
        not `counted` when its pauses came out uneven: its order is heard
        again first in the block."""
        first, second = self.pending
        self.pending = None
        d = Duel(len(self.duels) + 1, first, second, answer, counted=counted)
        self.duels.append(d)
        if not counted:
            self.block.insert(0, (first, second))
        k, m, same = self.counts()
        if same >= PAIR_SAME_STOP:
            self.ended, self.why = "done", "same"
        elif max(sure(k, m), sure(m, k)) >= PAIR_SURE:
            self.ended, self.why = "done", "clear"
        elif len(self.duels) >= self.cap:
            self.ended, self.why = "done", "cap"
        return d

    def counts(self) -> Tuple[int, int, int]:
        """(picks of yours, picks of the other, no difference) — counted rounds."""
        k = m = same = 0
        for d in self.duels:
            if not d.counted:
                continue
            if d.answer == "same":
                same += 1
                continue
            picked = d.first if d.answer == "first" else d.second
            if picked == self.yours:
                k += 1
            else:
                m += 1
        return k, m, same

    def winner(self) -> Optional[str]:
        k, m, _ = self.counts()
        return self.yours if k > m else self.other if m > k else None

    def steady(self) -> bool:
        k, m, _ = self.counts()
        return max(sure(k, m), sure(m, k)) >= PAIR_SURE

    def stop(self) -> None:
        self.pending = None
        self.ended = self.ended or "stopped"


# -- the sitting's silence ----------------------------------------------------------------

@dataclass
class Timing:
    """A filter's warm-up (§15.1, §16, AB-2 §13): `d` its output delay;
    `start` from the end of the fragment before to the moment it may resume
    (its pause, sent at Play's answer, answered — a build may hold that —
    and its first frame shown, whichever came last); `r` from its resume to
    its sound at the output beyond the lead (the pause holds at the lead's
    start: the whole lead plays out after the resume); `tail` how long after
    its last sound left the output its fragment's end showed (Status stopped
    and the meter quiet); the output rate it plays at; `grown` what its
    slips added to its start (a slip's step, held per filter: it stretches
    only the steps it plays in); `heard` once a whole play the person heard
    said its `d` and rate, not a warm-up alone (AB-DELAY-1)."""
    d: float
    start: float
    r: float
    tail: float
    rate: int
    grown: float = 0.0
    heard: bool = False


def silence(plays: Sequence[Timing], lead_s: float, ref: Optional[Timing] = None) -> float:
    """P of a pair's round (AB-2: per step, B-131; the chain plays
    unaligned since 2026-12-08) — what plays between two taps,
    every fragment of it at the same silence. The resume of the fragment
    that waits longest is never asked for before its pause has landed: after
    the end of the fragment before it in the step (the tail of each one
    followed by another), its own start to its first frame, the lead of
    `lead_s` and its resume's way to the output — plus MARGIN_S. `ref`, the
    side a one-fragment play is compared with (AB-3: a side played again
    alone, every step playing two), counts as one of its plays: the two
    silences are equal whenever the reference's own step needed no more — a
    replay is never played under its step's P all the same (its caller's
    floor)."""
    needs = list(plays) + ([ref] if ref is not None else [])
    return (max([t.tail for t in plays[:-1]], default=0.0)
            + max(t.start + t.grown + lead_s + t.r for t in needs) + MARGIN_S)


def need(a: Timing, b: Timing, form: str, lead_s: float) -> float:
    """The silence two filters' warm-ups say they need between them, the
    longer order: the pair's P of a round playing both (`silence`); the
    chain's own — the end before it shown, its start and its output delay
    (no lead, no pause; HQPlayer's zeros before the source, ~0.2 s in the
    lab, are not in a timing)."""
    if form == "chain":
        return max(a.tail + b.start + b.grown + b.d, b.tail + a.start + a.grown + a.d)
    return max(silence([a, b], lead_s), silence([b, a], lead_s))
