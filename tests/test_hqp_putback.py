"""The DSP put back after a restart the node asked for, judged by what
HQPlayer reads back — never by its Set*'s acceptance (HQP-HERE-2, B-305:
five put-backs on the master each logged ok and the filters stayed
HQPlayer's start defaults)."""
import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_hqp_backend import _read_on, fake, listens, output  # noqa: E402,F401

import hqp_here  # noqa: E402
from playback import hqp_link as hl  # noqa: E402

_MODES = (("[source]", -1), ("PCM", 0), ("SDM (DSD)", 1))
_RATES = (0, 44100, 88200, 768000)
_FILTERS = ("none", "IIR", "poly-sinc-lp", "poly-sinc-gauss-long", "sinc-L", "aclean-sinc-short",
            "aclean-sinc-long", "poly-sinc-gauss-hires-lp")
_SHAPERS = ("none", "TPDF", "NS5", "LNS15")


class Selection:
    """HQPlayer's DSP selection behind the fake's control: one list each,
    Set* moving the selection — or, `taken=False` for the filters, answering
    OK and keeping what it had (the master's case, whatever its cause)."""

    def __init__(self, fake):
        self.fake = fake
        self.at = {"mode": 1, "rate": 3, "nx": 6, "x1": 5, "shaper": 3}
        self.filters_taken = True
        self.rates = list(_RATES)
        orig = fake._dispatch

        def dispatch(cmd, attrs):
            answer = self._answer(cmd, attrs)
            if answer is None:
                return orig(cmd, attrs)
            with fake._lock:
                fake.commands.append((cmd, attrs))
            return answer
        fake._dispatch = dispatch

    def start_defaults(self):
        """What a restart comes back with: the file's defaults."""
        self.at = {"mode": 0, "rate": 0, "nx": 2, "x1": 2, "shaper": 1}

    def _answer(self, cmd, attrs):
        at = self.at
        if cmd == "GetModes":
            return "<GetModes>" + "".join(f'<ModesItem index="{i}" name="{n}" value="{v}"/>'
                                          for i, (n, v) in enumerate(_MODES)) + "</GetModes>"
        if cmd == "GetRates":
            return "<GetRates>" + "".join(f'<RatesItem index="{i}" rate="{r}"/>'
                                          for i, r in enumerate(self.rates)) + "</GetRates>"
        if cmd == "GetFilters":
            return "<GetFilters>" + "".join(f'<FiltersItem index="{i}" name="{n}" value="{40 + i}" arg="0"/>'
                                            for i, n in enumerate(_FILTERS)) + "</GetFilters>"
        if cmd == "GetShapers":
            return "<GetShapers>" + "".join(f'<ShapersItem index="{i}" name="{n}" value="{i}"/>'
                                            for i, n in enumerate(_SHAPERS)) + "</GetShapers>"
        if cmd == "State":
            return (f'<State mode="{at["mode"]}" rate="{at["rate"]}" filter="{at["nx"]}" filter1x="{at["x1"]}" '
                    f'filterNx="{at["nx"]}" shaper="{at["shaper"]}" volume="-3" '
                    f'active_mode="{at.get("active_mode", 0)}" active_rate="{at.get("active_rate", 0)}"/>')
        if cmd == "SetMode":
            at["mode"] = int(attrs["value"])
        elif cmd == "SetRate":
            at["rate"] = int(attrs["value"])
        elif cmd == "SetShaping":
            at["shaper"] = int(attrs["value"])
        elif cmd == "SetFilter":
            if self.filters_taken:
                at["nx"] = int(attrs["value"])
                at["x1"] = int(attrs.get("value1x", attrs["value"]))
        else:
            return None
        return f'<{cmd} result="OK"/>'


@pytest.fixture
def selection(fake, output, monkeypatch):
    monkeypatch.setattr(hqp_here, "here", lambda: hl.link_for("127.0.0.1", fake.port))
    return Selection(fake)


def _restart(selection):
    hqp_here.remember_dsp()
    selection.start_defaults()
    hqp_here.after_restart("done", {"answering": True})


def test_a_put_back_is_judged_by_what_hqplayer_reads_back_and_says_the_names(selection, caplog):
    caplog.set_level(logging.INFO, logger="hqp_here")
    _restart(selection)
    assert selection.at == {"mode": 1, "rate": 3, "nx": 6, "x1": 5, "shaper": 3}
    said = [r.getMessage() for r in caplog.records if "put back" in r.getMessage()]
    assert said == ["HQPlayer restarted; its DSP put back: PCM, 1x aclean-sinc-short, Nx aclean-sinc-long, "
                    "LNS15, 768 kHz"]


def test_a_put_back_hqplayer_accepted_and_did_not_take_is_said_with_both_names(selection, caplog):
    caplog.set_level(logging.INFO, logger="hqp_here")
    selection.filters_taken = False
    _restart(selection)
    said = [r for r in caplog.records if "put back" in r.getMessage()]
    assert [r.levelno for r in said] == [logging.WARNING]
    assert said[0].getMessage() == (
        "HQPlayer restarted; its DSP put back did not hold: asked PCM, 1x aclean-sinc-short, Nx aclean-sinc-long, "
        "LNS15, 768 kHz, it reads PCM, 1x poly-sinc-lp, Nx poly-sinc-lp, LNS15, 768 kHz (nothing refused)")


def test_the_rate_is_put_back_by_hz_when_the_restart_moved_its_list(selection, caplog):
    """A setting that restarts HQPlayer (48k DSD, the SDM pack, the device)
    moves its rate list with no mode moved: the rate goes back as what it
    is, at its place in the list read after the restart."""
    caplog.set_level(logging.INFO, logger="hqp_here")
    hqp_here.remember_dsp()
    selection.start_defaults()
    selection.at["mode"] = 1                 # it came back in the same mode: only the list moved
    selection.rates = [0, 44100, 48000, 88200, 96000, 768000]
    hqp_here.after_restart("done", {"answering": True})
    assert selection.at["rate"] == 5
    assert [r.getMessage() for r in caplog.records if "put back" in r.getMessage()] == [
        "HQPlayer restarted; its DSP put back: PCM, 1x aclean-sinc-short, Nx aclean-sinc-long, LNS15, 768 kHz"]


def test_held_reads_of_a_moved_mode_keep_no_lists_to_name_it_by(fake, output):
    mgr, b = output
    state = {"mode": 1, "rate": 3, "filter1x": 5, "filterNx": 6, "shaper": 3}
    lists = {"modes": [], "rates": [], "filters": [], "shapers": []}
    b._rate_reads = (state, lists)
    b._rate_sampled(dict(state, shaper=2))
    assert b._rate_reads == (dict(state, shaper=2), lists)
    b._rate_sampled(dict(state, mode=2))
    assert b._rate_reads == (dict(state, mode=2), None)


# -- the start settings (B-305 item 1) -----------------------------------------------

def test_the_start_settings_are_the_lists_values_of_what_state_points_to(selection):
    """<defaults> keeps the list item's `value`, never its place (H1, proved
    on the lab: HQP-HERE-2 § 2.2) — the fake's filter values are 40 + index."""
    selection.at = {"mode": 1, "rate": 3, "nx": 6, "x1": 5, "shaper": 3}
    assert hqp_here.start_settings() == {"start-mode": "0", "start-filter": "46", "start-filter1x": "45",
                                         "start-dither": "3", "start-samplerate": "768000"}


def test_an_sdm_selection_writes_the_sdm_keys_and_an_auto_rate_none(selection):
    selection.at = {"mode": 2, "rate": 0, "nx": 7, "x1": 4, "shaper": 2}
    assert hqp_here.start_settings() == {"start-mode": "1", "start-oversampling": "47",
                                         "start-oversampling1x": "44", "start-modulator": "2"}


def test_source_mode_is_refused_with_words(selection):
    selection.at = {"mode": 0, "rate": 0, "nx": 2, "x1": 2, "shaper": 1, "active_mode": 1, "active_rate": 11289600}
    with pytest.raises(hqp_here.NotRead, match="choose PCM or SDM first"):
        hqp_here.start_settings()


def test_an_unset_1x_slot_and_hqplayer_5_leave_the_files_1x_filter(selection, fake):
    selection.at = {"mode": 1, "rate": 3, "nx": 6, "x1": -1, "shaper": 3}
    assert "start-filter1x" not in hqp_here.start_settings()
    orig = fake._dispatch

    def no_slots(cmd, attrs):           # HQPlayer 5: State reports no slots
        answer = orig(cmd, attrs)
        return answer.replace(' filterNx="6"', "") if cmd == "State" else answer
    fake._dispatch = no_slots
    selection.at["x1"] = 5
    assert hqp_here.start_settings() == {"start-mode": "0", "start-filter": "46", "start-dither": "3",
                                         "start-samplerate": "768000"}


def test_a_run_lent_the_output_is_never_made_the_start_settings(selection, monkeypatch):
    from playback.manager import manager
    monkeypatch.setattr(type(manager), "held", property(lambda self: {"label": "The benchmark is running"}))
    asked = len(selection.fake.commands)
    with pytest.raises(hqp_here.NotRead, match="The benchmark is running"):
        hqp_here.start_settings()
    assert "GetFilters" not in [c for c, _ in selection.fake.commands[asked:]]


def test_no_hqplayer_here_or_none_answering_is_said(selection, monkeypatch):
    monkeypatch.setattr(hqp_here, "here", lambda: None)
    with pytest.raises(hqp_here.NotRead, match="not on this computer"):
        hqp_here.start_settings()

