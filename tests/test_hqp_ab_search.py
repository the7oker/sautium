"""AB-1's choices that need no HQPlayer (backend/playback/hqp_ab_search.py):
who is compared and who is left out with what reason, the search that
probes the strongest contrast first and narrows a bracket per axis, the
blind chain's drawn order and focus check, the swap rules, the pair's balanced order
and its stops, and the sitting's silence and lead (AB-1-DESIGN §9 tests
4–10 and 12, on the logic itself)."""

import random
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import pytest  # noqa: E402

from playback import hqp_ab_search as S  # noqa: E402


def F(name, order, *, speed=2.0, klass="ok", phase=0.0, cutoff=0.9, ringing=100.0,
      group=None, reaches=True, at=True):
    return S.Filter(name, order, speed, klass, reaches, group,
                    {"phase": phase, "cutoff": cutoff, "ringing": ringing} if at else None)


CHAMP = F("champ", 0, speed=2.0, phase=0.0, cutoff=0.90, ringing=100)
FIELD = [
    F("min-long", 1, phase=1.0, cutoff=0.91, ringing=110),        # far on phase only
    F("lin-low", 2, phase=0.0, cutoff=0.70, ringing=105),         # far on the cut
    F("lin-ring", 3, phase=0.0, cutoff=0.89, ringing=5000),       # far on ringing
    F("lin-mid", 4, phase=0.0, cutoff=0.80, ringing=120),
    F("int-a", 5, phase=0.5, cutoff=0.88, ringing=90),
    F("lin-ring2", 6, phase=0.0, cutoff=0.90, ringing=800),
]


# -- the screen (§4.1, test 12) -------------------------------------------------------------

def test_the_screen_leaves_out_each_with_its_reason_and_one_of_each_identical_group():
    filters = [CHAMP,
               F("slow", 1, speed=0.7, klass="no"),
               F("unmeasured", 2, speed=None, klass=None),
               F("stops", 3, reaches=False),
               F("no-atlas", 4, at=False),
               F("twin-of-champ", 5, group="g0"),
               F("a1", 6, speed=1.5, group="g1"),
               F("a2", 7, speed=2.5, group="g1"),           # the faster of its group stays
               F("tight", 8, klass="tight", speed=1.1)]
    champ = S.Filter(**{**CHAMP.__dict__, "group": "g0"})
    sc = S.screen([champ] + filters[1:], champ, atlas=True)
    assert [f.name for f in sc.candidates] == ["a2", "tight"]
    assert sc.left_out == {"too_slow": ["slow"], "not_measured_here": ["unmeasured"],
                           "rate": ["stops"], "not_in_atlas": ["no-atlas"],
                           "identical": ["twin-of-champ", "a1"]}


def test_before_the_atlas_the_pairs_list_keeps_what_runs_here_a_to_z():
    filters = [CHAMP, F("zeta", 1), F("Alpha", 2), F("slow", 3, klass="no", speed=0.5),
               F("unmeasured", 4, klass=None, speed=None), F("no-atlas", 5, at=False)]
    sc = S.seconds(filters, CHAMP, atlas=False)
    assert [f.name for f in sc.candidates] == ["Alpha", "no-atlas", "zeta"]
    assert sc.left_out == {"too_slow": ["slow"], "not_measured_here": ["unmeasured"]}


def test_the_atlas_axes_come_from_its_context_fields():
    ctx = {"phase": "minimum", "f_3db_khz": 21.0, "pre_ring_ms_100": 0.0, "post_ring_ms_100": 2.0}
    assert S.axes_of(ctx, 44100) == {"phase": 1.0, "cutoff": pytest.approx(21000 / 22050),
                                     "ringing": pytest.approx(88.2)}
    assert S.axes_of({"void": ["x"]}, 44100) is None
    assert S.axes_of({"phase": "linear"}, 44100) is None


# -- the search (§14.3) --------------------------------------------------------------------

def test_the_first_probe_is_the_strongest_contrast_and_nearest_on_the_others():
    s = S.Search(FIELD, CHAMP)
    p = s.next_probe()
    # phase moves 0 → 1 (the whole axis) with the others nearly the champion's
    assert (p.name, p.axis) == ("min-long", "phase")


def test_no_difference_closes_the_axis_and_the_next_axis_is_probed():
    s = S.Search(FIELD, CHAMP)
    p = s.next_probe()
    s.record(p.axis, "champ", p.name, "same", champion="champ")
    q = s.next_probe()
    assert q.axis != "phase" and s.brackets["phase"].closed


def test_worse_closes_the_far_side_and_the_next_probe_lies_between():
    s = S.Search(FIELD, CHAMP)
    s.axis = "ringing"
    p = s.next_probe()
    assert p.name == "lin-ring"                           # the farthest on ringing
    s.record("ringing", "champ", "lin-ring", "worse", champion="champ")
    q = s.next_probe()
    assert q.axis == "ringing" and q.name == "lin-ring2"  # between, not past it
    assert s.brackets["ringing"].hi == s.place["lin-ring"]["ringing"]


def test_better_moves_the_champion_and_closes_the_side_it_left():
    s = S.Search(FIELD, CHAMP)
    s.axis = "ringing"
    s.record("ringing", "champ", "lin-ring", "better", champion="lin-ring")
    assert s.champion == "lin-ring"
    assert s.brackets["ringing"].lo == s.place["champ"]["ringing"]
    q = s.next_probe()
    assert q.axis == "ringing" and s.place["champ"]["ringing"] < s.place[q.name]["ringing"]


def _duel(axis, first, second, answer, counted=True):
    return {"axis": axis, "first_name": first, "second_name": second, "answer": answer,
            "check_step": False, "counted": counted}


def test_earlier_answers_order_the_search_and_never_close_an_axis():
    """AB-4 item 1 (the owner, 2026-12-09: an earlier "no difference" is no
    reason to block testing): every axis heard as no difference before stays
    open — it goes last; one an earlier answer moved goes first, its first
    probe on the side left open; the sitting's own brackets start open."""
    s = S.hint(S.Search(FIELD, CHAMP), [_duel("phase", "champ", "min-long", "same"),
                                        _duel("cutoff", "champ", "lin-low", "first"),
                                        _duel("ringing", "champ", "lin-ring", "same", counted=False)])
    assert not any(b.closed or b.probed for b in s.brackets.values())
    assert s.rank == {"phase": S.SAME_BEFORE, "cutoff": S.POINTED, "ringing": S.UNASKED}
    p = s.next_probe()
    # the cut first, between yours and the one heard as worse there
    assert p.axis == "cutoff" and p.name == "lin-mid"
    every = S.hint(S.Search(FIELD, CHAMP), [_duel(a, "champ", n, "same") for a, n in
                                            (("phase", "min-long"), ("cutoff", "lin-low"), ("ringing", "lin-ring"))])
    assert every.next_probe() is not None and S.pool(every)


def test_within_one_sitting_no_difference_still_closes_its_axis():
    s = S.Search(FIELD, CHAMP)
    p = s.next_probe()
    s.record(p.axis, "champ", p.name, "same", champion="champ")
    assert s.brackets[p.axis].closed and s.next_probe().axis != p.axis


def test_a_filter_picked_better_in_an_earlier_build_is_heard_first_as_a_hint():
    """AB-4 item 3: a winner carried across HQPlayer builds is the first
    candidate, on the axis it differs most on; never the champion, never
    one no longer hearable; heard once."""
    s = S.hint(S.Search(FIELD, CHAMP), [], winners=["champ", "gone", "lin-ring2", "int-a"])
    assert s.first == ["gone", "lin-ring2", "int-a"]
    p = s.next_probe()
    assert (p.name, p.axis) == ("lin-ring2", "ringing")
    assert S.pool(s)[0] == "lin-ring2"
    s.record(p.axis, "champ", p.name, "worse", champion="champ")
    assert s.next_probe().name == "int-a"


def test_the_12_09_sitting_on_the_shipped_atlas_reaches_sinc_mg_first():
    """The diagnosis (AB-4): on HQPlayer 6.4.2, 48 kHz → 768 kHz, from
    poly-sinc-aclean-ext2, three "no difference" closed every axis after
    three of six steps (gauss-hires-mp, xtr-mp, minringFIR-mp, each the
    faster), and the next sitting had nothing left. Now the next sitting
    opens, and sinc-MG — his pick on 6.4.0 — is heard first."""
    import hqp_atlas
    atlas = hqp_atlas.read(hqp_atlas.SHIPPED, None)
    engine = atlas.engine_for("6.4.2", "filter")
    fs = []
    for i, entry in enumerate(sorted(atlas._engines[engine][hqp_atlas.KINDS["filter"]].values(),
                                     key=lambda e: e["name"])):
        found = atlas.lookup("filter", entry["name"], engine, "pcm")
        if found.state in ("measured", "pcm-measurement"):
            ident = atlas.identical(found)
            fs.append(S.Filter(entry["name"], i, 10.0, "ok", group=ident[0]["id"] if ident else None,
                               at=S.axes_of(entry["contexts"].get("1x-48k-768k"), 48000)))
    own = next(f for f in fs if f.name == "poly-sinc-aclean-ext2")
    sc = S.screen(fs, own, atlas=True)
    assert "sinc-MG" in [f.name for f in sc.candidates]
    # "no difference" keeps the faster each time, as he heard it
    chain = S.Chain(S.Search(sc.candidates, own), own)
    chain.speed = lambda name: 1.0 if name == chain.champion else 100.0
    heard = []
    while (step := chain.step()) is not None:
        heard.append((step.probe.axis, step.probe.name))
        chain.answer("same")
    assert heard == [("phase", "poly-sinc-gauss-hires-mp"), ("cutoff", "poly-sinc-xtr-mp"),
                     ("ringing", "minringFIR-mp")]
    assert chain.ended == "done" and chain.steps_left == 3 and chain.only_same() and chain.can_more()
    duels = [_duel(d.axis, d.first, d.second, d.answer) for d in chain.duels]
    nxt = S.hint(S.Search(sc.candidates, own), duels, winners=["sinc-MG"])
    assert nxt.next_probe().name == "sinc-MG"
    nxt.first.clear()
    assert nxt.next_probe() is not None


def test_keep_listening_opens_the_axes_again_for_a_full_round():
    c = _chain()
    _play(c, "same", "same", "same")
    assert c.step() is None and c.ended == "done" and c.steps_left == S.CHAIN_STEPS - 3
    heard = {d.second for d in c.duels}
    assert c.more() and c.ended is None and c.steps_left == S.CHAIN_STEPS
    # its steps counted on from the first round's (review round 1)
    assert c.budget == 3 + S.CHAIN_STEPS
    step = c.step()
    assert step is not None and step.probe.name not in heard
    c = _chain([F("only", 1, phase=1.0)])
    _play(c, "same")
    assert c.step() is None and c.ended == "done" and not c.can_more() and not c.more()


def test_a_pick_a_failed_check_set_aside_is_no_pick():
    """Review round 2 (AB-4 item 4): the one to beat changed on "same", a
    check passed, changed again on "better", then a failed check — the one
    to beat back on the "same" change: read off the duels still counted, it
    is "no difference" alone, and the end says lighter, never preferred."""
    field = [F(f.name, f.order, speed=10.0, phase=f.at["phase"], cutoff=f.at["cutoff"],
               ringing=f.at["ringing"]) for f in FIELD]
    c = S.Chain(S.Search(field, CHAMP), CHAMP)
    for a in ("same", "worse", "worse", "better", "worse", "same"):
        if c.step() is None:
            break
        c.answer(a)
    assert c.ended == "break" and c.winner() == c.champion != c.start
    assert c.only_same()


def test_a_chain_that_spent_its_steps_is_not_offered_more():
    """Review round 1: "Keep listening" is for every axis closed before the
    steps ran out — never after a sitting took all of them."""
    field = [F(f"f{i}", i, phase=i / 20, cutoff=(i * 7 % 20) / 20, ringing=float(i * 13 % 20))
             for i in range(1, 20)]
    c = _chain(field)
    while c.step() is not None:
        c.answer("better")
    assert c.ended == "done" and c.out_of == "steps" and c.steps_left == 0
    assert not c.can_more() and not c.more()


def test_a_winner_by_no_difference_alone_is_told_from_one_preferred():
    """AB-4 item 4, AB-5: "no difference" still moves the one to beat to the
    faster one within the sitting (Q13); the end offers it as lighter where
    every change was on "no difference", as preferred after one "better"."""
    c = _chain([F("fast", 1, speed=3.0, phase=1.0), F("fast2", 2, speed=5.0, cutoff=0.5)])
    _play(c, "same", "same")
    assert c.winner() == "fast2" and c.only_same() and c.start == "champ"
    c = _chain([F("fast", 1, speed=3.0, phase=1.0), F("fast2", 2, speed=5.0, cutoff=0.5)])
    _play(c, "better", "same")
    assert c.winner() == "fast2" and not c.only_same()
    c = _chain([F("close", 1, speed=2.1, phase=1.0)])
    _play(c, "same")
    assert c.winner() is None


def test_the_pool_is_the_answer_trees_first_probes_and_bounded():
    s = S.Search(FIELD, CHAMP)
    pool = S.pool(s, limit=4)
    assert len(pool) == 4 and pool[0] == "min-long"
    assert set(S.pool(s)) <= {f.name for f in FIELD}


# -- the chain (§1.1, tests 4–8) -----------------------------------------------------------------

def _chain(field=FIELD, champ=CHAMP, **kw):
    return S.Chain(S.Search(field, champ), champ, **kw)


def _play(chain, *answers):
    """Each step answered by the candidate's outcome; the steps as played."""
    played = []
    for a in answers:
        step = chain.step()
        played.append(step)
        chain.answer(a)
    return played


def test_every_step_plays_the_one_to_beat_and_a_probe_in_an_order_drawn_per_step():
    """AB-5 (the owner, 2026-12-10): each step plays A and B, the order
    drawn per step; what it compares is the one to beat and the probe, and
    the duel names them by role whatever the order heard."""
    firsts = set()
    for seed in range(40):
        c = _chain(rng=random.Random(seed))
        step = c.step()
        assert sorted(step.plays) == sorted(["champ", step.probe.name])
        assert (step.ref, step.name) == ("champ", step.probe.name)
        firsts.add(step.plays[0] == "champ")
        d = c.answer("better")
        assert (d.first, d.second, d.answer) == ("champ", step.name, "second")
        assert d.second_first == (step.plays[0] == step.name)
        # the probe preferred is the one to beat from the next step on
        nxt = c.step()
        assert nxt.ref == step.name and nxt.name not in ("champ", step.name)
    assert firsts == {True, False}


def test_the_side_tapped_is_read_by_who_played_there():
    for seed in range(20):
        c = _chain(rng=random.Random(seed))
        step = c.step()
        a_is_probe = step.plays[0] == step.name
        assert c.outcome("a") == ("better" if a_is_probe else "worse")
        assert c.outcome("b") == ("worse" if a_is_probe else "better")
        assert c.outcome("same") == "same"


def test_over_a_sitting_the_one_to_beat_plays_first_in_half_the_steps():
    """C1: the draw is balanced over the sitting's steps in blocks of two —
    listeners lean to the second heard, and the lean must favour neither
    the candidates nor the one to beat."""
    field = [F(f"f{i}", i, phase=i / 20, cutoff=(i * 7 % 20) / 20, ringing=float(i * 13 % 20))
             for i in range(1, 20)]
    orders = set()
    for seed in range(300):
        c = _chain(field, rng=random.Random(seed))
        firsts = []
        while (step := c.step()) is not None:
            firsts.append(step.plays[0] == step.ref)
            c.answer("better")
            if len(firsts) % 2 == 0:
                assert firsts.count(True) == len(firsts) // 2
        assert len(firsts) == S.CHAIN_STEPS
        orders.add(tuple(firsts[:2]))
    assert orders == {(True, False), (False, True)}            # not fixed within a block


def test_after_an_answer_for_the_one_to_beat_the_same_two_play_again_in_a_fresh_order():
    """The focus check, blind (AB-5 Q3): the same two as an ordinary step,
    the order drawn afresh — never a forced swap, which could be answered
    without listening."""
    same_order = set()
    for seed in range(60):
        c = _chain(rng=random.Random(seed))
        first, = _play(c, "worse")
        check = c.step()
        assert check.kind == "check" and (check.ref, check.name) == (first.ref, first.name)
        same_order.add(check.plays == first.plays)
        d = c.answer("worse")                       # the one to beat again: passed
        assert d.check and (d.first, d.second, d.answer) == ("champ", first.name, "first")
        assert c.ended is None and c.step().kind == "next"
        assert c.steps_left == S.CHAIN_STEPS - 1    # the check is no step of the budget
    assert same_order == {True, False}


def test_a_failed_focus_check_sets_the_answers_since_aside_and_undoes_the_change():
    for failed in ("same", "better"):
        c = _chain()
        _play(c, "better", "worse", failed)
        assert c.ended == "break" and c.champion == "champ" and c.winner() is None
        assert [x.counted for x in c.duels] == [False, False, False]
        assert c.step() is None


def test_a_passed_check_keeps_what_came_before_it():
    c = _chain()
    _play(c, "better", "worse", "worse", "worse", "same")
    assert c.ended == "break" and c.champion == c.duels[0].second
    assert [x.counted for x in c.duels] == [True, True, True, False, False]


def test_a_probe_preferred_is_the_one_to_beat_at_once_and_their_own_stays_the_start():
    c = _chain()
    step = c.step()
    c.answer("better")
    assert c.champion == step.name and c.duels[0].swapped is True
    assert c.start == "champ" and c.winner() == step.name


def test_no_difference_keeps_the_faster_only_past_ten_per_cent():
    fast = [F("fast", 1, speed=3.0, phase=1.0)]
    close = [F("close", 1, speed=2.1, phase=1.0)]
    c = _chain(fast)
    _play(c, "same")
    assert c.champion == "fast" and c.duels[0].swapped is True
    c = _chain(close)
    _play(c, "same")
    assert c.champion == "champ" and c.duels[0].swapped is False


def test_a_winner_that_costs_clearly_more_than_theirs_is_known_at_the_end():
    """§5.2's rule, said at the end since AB-5: near real time, or under
    half their own speed — never asked mid-sitting."""
    for field, costly in (([F("tight", 1, klass="tight", speed=1.9, phase=1.0)], True),
                          ([F("slow-ish", 1, speed=0.9, phase=1.0)], True),        # under half of 2.0
                          ([F("light", 1, speed=1.6, phase=1.0)], False)):
        c = _chain(field)
        step = c.step()
        c.answer("better")
        assert c.step() is None or c.step().kind == "next"     # nothing waits for a decision
        assert c.winner() == step.name and c.costly(step.name) is costly


def test_the_chain_ends_at_its_cap_or_when_no_probe_is_left():
    c = _chain(steps=2)
    _play(c, "same", "same")
    assert c.step() is None and c.ended == "done"
    c = _chain([F("only", 1, phase=1.0)])
    _play(c, "same")
    assert c.step() is None and c.ended == "done"


# -- two filters, blind (§14.3, tests 9–10) --------------------------------------------------------

def test_after_every_second_round_each_side_has_played_first_in_half():
    orders = set()
    for seed in range(1000):
        p = S.Pair("yours", "other", random.Random(seed), cap=10)
        firsts = []
        for _ in range(10):
            o = p.order()
            if o is None:
                break
            firsts.append(o[0])
            p.pending = None                  # heard, not answered: the order alone
            if len(firsts) % 2 == 0:
                assert firsts.count("yours") == len(firsts) // 2
        orders.add(tuple(firsts[:2]))
    assert orders == {("yours", "other"), ("other", "yours")}      # not fixed within a block


def test_the_pair_stops_on_two_no_differences_a_clear_pick_or_the_cap():
    p = S.Pair("a", "b", random.Random(1))
    p.order(); p.answer("same")
    p.order(); p.answer("same")
    assert p.ended == "done" and p.why == "same"
    p = S.Pair("a", "b", random.Random(1))
    for _ in range(4):
        first, _second = p.order()
        p.answer("first" if first == "b" else "second")            # b each time
    assert p.why == "clear" and p.winner() == "b" and p.steady()
    p = S.Pair("a", "b", random.Random(1))
    for i in range(10):
        first, _second = p.order()
        picked_a = i % 2 == 0
        p.answer("first" if (first == "a") == picked_a else "second")
    assert p.why == "cap" and p.winner() is None and not p.steady()


def test_the_beta_rule():
    assert S.sure(4, 0) >= S.PAIR_SURE > S.sure(3, 0)
    assert S.sure(5, 0) == pytest.approx(1 - 1 / 64)
    assert S.sure(3, 3) == pytest.approx(0.5)


# -- the silence and the lead (§15.1, §16) ------------------------------------------------------------

def test_a_steps_silence_waits_for_its_own_slowest_end_start_and_resume():
    t = [S.Timing(d=1.0, start=0.0, r=2.0, tail=0.4, rate=705600),
         S.Timing(d=3.2, start=0.1, r=4.3, tail=2.6, rate=705600)]
    # the end of the first before the second (its tail), then the slowest start
    # to a first frame, the lead, the resume's way — the last one's tail is no
    # part of it: an answer comes only after it
    assert S.silence(t, 1.0) == pytest.approx(0.4 + (0.1 + 1.0 + 4.3) + 0.5)
    assert S.silence(t[::-1], 1.0) == pytest.approx(2.6 + (0.1 + 1.0 + 4.3) + 0.5)
    # a longer lead lengthens every resume's way to the output
    assert S.silence(t, 1.5) == pytest.approx(0.4 + (0.1 + 1.5 + 4.3) + 0.5)


def test_a_slow_filter_stretches_only_the_steps_it_is_in():
    """AB-2, B-131: P per step from its own filters — a slow start is paid
    only where that filter plays, or is the fragment a one-fragment step is
    compared with."""
    fast = S.Timing(d=1.0, start=0.2, r=1.1, tail=0.3, rate=705600)
    other = S.Timing(d=1.0, start=0.3, r=1.2, tail=0.3, rate=705600)
    slow = S.Timing(d=1.0, start=8.0, r=1.1, tail=0.3, rate=705600)
    assert S.silence([fast, other], 1.0) == pytest.approx(0.3 + (0.3 + 1.0 + 1.2) + 0.5)
    assert S.silence([fast, slow], 1.0) == pytest.approx(0.3 + (8.0 + 1.0 + 1.1) + 0.5)
    # one fragment: its own need, or the reference's when that is longer
    assert S.silence([other], 1.0) == pytest.approx((0.3 + 1.0 + 1.2) + 0.5)
    assert S.silence([other], 1.0, slow) == pytest.approx((8.0 + 1.0 + 1.1) + 0.5)
    # a slip's step is held by its filter
    grown = S.Timing(d=1.0, start=0.3, r=1.2, tail=0.3, rate=705600, grown=0.1)
    assert S.silence([grown], 1.0) == pytest.approx(S.silence([other], 1.0) + 0.1)


def test_long_start_is_a_reason_between_the_benchmarks_slow_start_and_a_refusal():
    assert S.REASONS.index("slow_start") + 1 == S.REASONS.index("long_start") == S.REASONS.index("refused") - 1
    assert S.START_MAX_S == 10.0


def test_the_silence_two_filters_need_is_the_longer_order_of_their_form():
    """AB-3 § 0.19: what a candidate is held to beside theirs. The pair: P
    of a round playing both, whichever plays first; the chain: the end
    before shown, the next one's start and output delay (no lead, no
    pause)."""
    theirs = S.Timing(d=1.0, start=0.3, r=1.2, tail=0.8, rate=705600)
    long_d = S.Timing(d=36.7, start=0.3, r=36.4, tail=37.6, rate=705600)
    assert S.need(theirs, long_d, "pair", 0.5) == pytest.approx(37.6 + (0.3 + 0.5 + 36.4) + 0.5)
    assert S.need(theirs, long_d, "pair", 0.5) == S.need(long_d, theirs, "pair", 0.5)
    assert S.need(theirs, long_d, "chain", 0.0) == pytest.approx(max(0.8 + 0.3 + 36.7, 37.6 + 0.3 + 1.0))
    assert S.need(theirs, theirs, "pair", 0.5) == pytest.approx(S.silence([theirs, theirs], 0.5))
    assert S.need(theirs, theirs, "chain", 0.0) == pytest.approx(0.8 + 0.3 + 1.0)


def test_long_pause_is_a_reason_and_its_bound_ten_seconds():
    assert "long_pause" in S.REASONS
    assert S.SILENCE_MAX_S == 10.0


# -- the assistant's door (§7.1, §14.3) ----------------------------------------------------------

def test_an_hqp_ab_block_carries_one_filter_name():
    from tools.block_parser import parse_blocks_payload
    blocks = parse_blocks_payload('[{"kind": "hqp_ab", "items": [{"filter": " sinc-M "}, {"filter": "xla"}]},'
                                  ' {"kind": "hqp_ab", "items": [{"filter": ""}]}]')
    assert blocks == [{"kind": "hqp_ab", "items": [{"filter": "sinc-M"}]}]


def test_the_dominant_reason_left_out_the_most_ties_in_its_order():
    s = S.Screened([])
    assert s.dominant() is None
    for name in ("a", "b"):
        s.leave("too_slow", name)
    s.leave("not_measured_here", "c")
    assert s.dominant() == "too_slow"
    s.leave("not_measured_here", "d")
    assert s.dominant() == "not_measured_here"          # a tie: the earlier reason
    s.leave("slow_start", "e")
    s.leave("slow_start", "f")
    s.leave("slow_start", "g")
    assert s.dominant() == "slow_start"


def test_a_filter_asked_and_answered_without_a_speed_is_left_out_as_its_answer():
    champion = S.Filter("own", 0, 2.0, "ok", at={"phase": 0.0, "cutoff": 0.9, "ringing": 300.0})
    slow = S.Filter("h", 1, None, None, asked="slow_start")
    never = S.Filter("n", 2, None, None)
    out = S.screen([champion, slow, never], champion, atlas=False)
    assert out.left_out == {"slow_start": ["h"], "not_measured_here": ["n"]}


# -- AB-3 ---------------------------------------------------------------------------------------

def test_no_filter_is_left_out_on_a_guess_the_speed_play_decides():
    """AB-4 item 2: with no mark of this build at the track's key, a filter a
    speed play can read is a candidate whatever its prior says — the play
    decides; where none can, a prior that keeps up admits it; a mark at the
    key wins, a dropout there said as one."""
    champion = S.Filter("own", 0, 2.0, "ok", at={"phase": 0.0, "cutoff": 0.9, "ringing": 300.0})
    at = {"phase": 1.0, "cutoff": 0.9, "ringing": 300.0}
    owed = S.Filter("o", 1, None, None, at=at, prior_speed=1.2, prior="slow", owed=True)
    admitted = S.Filter("t", 2, None, None, at=at, prior_speed=1.6, prior="ok")
    unread = S.Filter("u", 3, None, None, at=at)
    marked = S.Filter("m", 4, 0.8, "no", prior_speed=3.0, prior="ok")      # the key's own mark wins
    dropped = S.Filter("d", 5, 1.3, "no", dropout=True)
    out = S.screen([champion, owed, admitted, unread, marked, dropped], champion, atlas=True)
    assert [f.name for f in out.candidates] == ["o", "t"]
    assert out.left_out == {"not_measured_here": ["u"], "too_slow": ["m"], "drops_out": ["d"]}
    assert {"not_measured_here", "too_slow", "drops_out"} <= S.TRYABLE
    assert not {"refused", "rate", "not_in_atlas", "identical"} & S.TRYABLE


def test_a_filter_the_picker_shows_keeping_up_is_never_left_out_as_slow():
    """One verdict (the design session, 2026-12-09): a mark of this build at
    the key in class ok or tight — the picker's green or amber — is a
    candidate."""
    champion = S.Filter("own", 0, 2.0, "ok", at={"phase": 0.0, "cutoff": 0.9, "ringing": 300.0})
    at = {"phase": 1.0, "cutoff": 0.9, "ringing": 300.0}
    fs = [champion, S.Filter("g", 1, 5.05, "ok", at=at, prior="slow"),
          S.Filter("a", 2, 1.1, "tight", at=at)]
    assert [f.name for f in S.screen(fs, champion, atlas=True).candidates] == ["g", "a"]


def test_an_identical_group_keeps_a_member_measured_here_before_one_a_prior_admits():
    champion = S.Filter("own", 0, 2.0, "ok", at={"phase": 0.0, "cutoff": 0.9, "ringing": 300.0})
    at = {"phase": 1.0, "cutoff": 0.9, "ringing": 300.0}
    measured = S.Filter("a", 1, 1.4, "ok", group="g", at=at)
    twin = S.Filter("b", 2, None, None, group="g", at=at, prior_speed=9.0, prior="ok")
    out = S.screen([champion, measured, twin], champion, atlas=True)
    assert [f.name for f in out.candidates] == ["a"] and out.left_out == {"identical": ["b"]}


def test_a_round_not_counted_is_heard_again_first_and_counts_for_no_stop_but_the_cap():
    """Q12: a round whose pauses came out uneven stays uncounted; its order
    goes back to the head of its block; PAIR_CAP counts every round heard."""
    p = S.Pair("a", "b", random.Random(3), cap=4)
    order = p.order()
    p.answer("same", counted=False)
    assert p.order() == order                 # heard again first
    p.answer("same", counted=False)
    assert p.counts() == (0, 0, 0) and p.ended is None    # two uncounted "same" stop nothing
    for _ in range(2):
        p.order()
        p.answer("same", counted=False)
    assert p.ended == "done" and p.why == "cap"
    p = S.Pair("a", "b", random.Random(3))
    for _ in range(2):
        p.order()
        p.answer("same")
    assert p.why == "same"


def test_the_pool_warmed_ahead_follows_the_answers_from_where_they_left_it():
    """Q15: after an answer, the filters the tree reaches next from the new
    state are what the next warm-up takes — the next step's probe among
    them, and none of what was heard."""
    c = _chain()
    step = c.step()
    c.answer("better")
    ahead = S.pool(c.search, steps=S.AHEAD)
    nxt = c.step()
    assert nxt.probe.name == ahead[0] and step.probe.name not in ahead
    assert 1 <= len(ahead) <= 4
