"""HQP-SERVICE-1: HQPlayer on the node's own machine — the host agent's
verbs on the one unit the host recorded, HQPlayer's settings written to its
files from an allowlist, the console setup's `./sautium hqplayer`, and the
node's ear for the DAC. No real unit and no real HQPlayer: systemctl is a
recorder, HQPlayer's control a socket of the test's."""

import importlib.util
import json
import re
import socket
import sys
import threading
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "backend"))


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ha = _load(REPO / "scripts" / "host_agent.py", "host_agent_hqp")

# The two files as read on 2026-12-01 (HQP-SERVICE-1 §6.1): their shapes, values of the test's own
PI_XML = ('<?xml version="1.0" encoding="UTF-8"?>\n<hqplayer>\n'
          ' <engine adaptive_rate="1" auto_family="1" cd_drive="/dev/cdrom" channels="2" cuda="0" '
          'direct_sdm="0" type="alsa" volume_limit="0.00000000000000000">\n'
          '  <defaults bitrate="49152000" filter="40" mode="-1" samplerate="768000"/>\n'
          '  <alsa any_dsd="1" channel_offset="0" dac_bits="0" device="hw:CARD=Standa,DEV=0" dualwire="0" '
          'pack_sdm="0" period_time="0"/>\n'
          ' </engine>\n <log enabled="0"/>\n <upnp configid="1" freewheel="1"/>\n</hqplayer>\n')
CONF = "[MainWindow]\nnetwork=true\nvolume=-3\n\n[Other]\nnetwork=false\n"
CARDS = (" 0 [vc4hdmi0       ]: vc4-hdmi - vc4-hdmi-0\n"
         "                      vc4-hdmi-0\n"
         " 3 [Standa         ]: USB-Audio - Cyan 2\n"
         "                      Holo Audio Cyan 2 at usb-xhci-hcd.1-1, high speed\n")


@pytest.fixture
def checkout(tmp_path):
    root = tmp_path / "sautium"
    (root / "host" / "bin").mkdir(parents=True)
    (root / "run" / "requests").mkdir(parents=True)
    (root / "host" / "agent.env").write_text("SAUTIUM_HOST_CHANNEL_KEY=" + "ab" * 32 + "\n")
    return root


@pytest.fixture
def hqp(tmp_path, checkout, monkeypatch):
    """HQPlayer's two files, its record, the machine's cards, and systemd as
    a recorder whose unit runs the recorded binary."""
    folder = tmp_path / "home" / ".hqplayer"
    folder.mkdir(parents=True)
    (folder / "settings.xml").write_text(PI_XML)
    (folder / "settings.xml").chmod(0o600)
    conf = tmp_path / "home" / ".config" / "Signalyst" / "HQPlayer 5 Desktop.conf"
    conf.parent.mkdir(parents=True)
    conf.write_text(CONF)
    binary = tmp_path / "usr" / "bin" / "hqplayer6desktop"
    binary.parent.mkdir(parents=True)
    binary.write_text("")
    record = {"unit": "hqplayer-desktop.service", "made": False, "binary": str(binary),
              "folder": str(folder), "conf": str(conf)}
    (checkout / "host" / "hqplayer.json").write_text(json.dumps(record))
    cards = tmp_path / "cards"
    cards.write_text(CARDS)
    monkeypatch.setattr(ha, "ALSA_CARDS", cards)
    unit = {"LoadState": "loaded", "ActiveState": "active", "SubState": "running", "Result": "success",
            "ExecStart": f"{{ path={binary} ; argv[]={binary} ; }}", "UnitFileState": "disabled"}
    calls = []

    class Done:
        def __init__(self, code=0):
            self.returncode, self.stdout, self.stderr = code, b"", b""

    def systemctl(*args, timeout=120):
        calls.append((args, (folder / "settings.xml").read_text(), conf.read_text()))
        if args[0] == "stop":
            unit["ActiveState"], unit["SubState"] = "inactive", "dead"
        elif args[0] in ("start", "restart"):
            unit["ActiveState"], unit["SubState"] = "active", "running"
        return Done(0)

    monkeypatch.setattr(ha, "_systemctl", systemctl)
    monkeypatch.setattr(ha, "hqp_show", lambda name: dict(unit))
    monkeypatch.setattr(ha, "hqp_wait_answering", lambda *a, **k: True)
    return {"folder": folder, "conf": conf, "record": record, "unit": unit, "calls": calls,
            "binary": binary}


# -- the allowlist ---------------------------------------------------------------

def test_the_agent_and_the_node_agree_on_the_settings():
    import host_channel
    assert set(ha.HQP_SETTINGS) == set(host_channel.HQP_SETTINGS)
    assert ha.HQP_SET_MAX == host_channel.HQP_SET_MAX <= 255
    for key, values in ha.HQP_SETTINGS.items():
        assert (values is None) == (host_channel.HQP_SETTINGS[key] is None)
        if values is not None:
            assert set(values) == set(host_channel.HQP_SETTINGS[key]), key
    assert set(host_channel.HQP_VERBS) <= set(host_channel.VERBS)
    assert not any("volume" in e.attribute or e.attribute == "gain_comp"
                   for values in ha.HQP_SETTINGS.values() if values for edits in values.values() for e in edits)
    # the screen's rows are the node's list: every key once, each value with its words
    keys = [row["key"] for row in host_channel.HQP_ROWS]
    assert len(keys) == len(set(keys)) and set(keys) | {"alsa-device"} == set(host_channel.HQP_SETTINGS)
    assert all(label for row in host_channel.HQP_ROWS for _, label in row["values"])
    # a key that changes a level says so in its row (HQP-HERE-2 § 0.4)
    assert "hint" in next(row for row in host_channel.HQP_ROWS if row["key"] == "dsd-6db")
    # the start settings: the same keys, of the same forms, every one in <defaults>
    assert host_channel.HQP_START == {key: form for key, (_, form) in ha.HQP_START.items()}
    assert {attribute for attribute, _ in ha.HQP_START.values()} == {
        "mode", "filter", "filter1x", "dither", "samplerate", "oversampling", "oversampling1x", "modulator", "bitrate"}


def test_a_backends_own_setting_goes_to_the_backend_hqplayer_uses():
    """DAC bits and 48k DSD are kept per output backend: written where
    `engine@type` names, as HQPlayer's window shows the selected one's."""
    nets = PI_XML.replace('type="alsa"', 'type="network"').replace(
        "  <alsa ", '  <network any_dsd="0" dac_bits="32" device="x"/>\n  <alsa ')
    after = ha._apply(nets, "xml", ha.HQP_SETTINGS["dac-bits"]["24"])
    assert after == nets.replace('<network any_dsd="0" dac_bits="32"', '<network any_dsd="0" dac_bits="24"')
    after = ha._apply(PI_XML, "xml", ha.HQP_SETTINGS["dsd-48k"]["off"])
    assert after == PI_XML.replace('<alsa any_dsd="1"', '<alsa any_dsd="0"')
    with pytest.raises(ha.Refusal, match="its output"):
        ha._apply(PI_XML.replace(' type="alsa"', ""), "xml", ha.HQP_SETTINGS["dac-bits"]["24"])


@pytest.mark.parametrize("name", [
    "hqplayer-set.volume-limit.0", "hqplayer-set.log.maybe", "hqplayer-set.log.on.x", "hqplayer-set..on",
    "hqplayer-set.LOG.on", "hqplayer-set.log." + "a" * 33, "hqplayer-set.dac-bits.33", "hqplayer-set.dac-bits.7",
    "hqplayer-set.blocks.17", "hqplayer-set.start-filter.1000", "hqplayer-set.start-mode.2",
    "hqplayer-set.start-samplerate.0", "hqplayer-set.start-volume.0",
    "hqplayer-set.network.off.volume-limit.0", "hqplayer-set.network.off.log", "hqplayer-set.network.off..x",
    "hqplayer-set" + ".log.on" * 35,
])
def test_a_name_the_allowlist_does_not_know_refuses_the_whole_batch(hqp, name):
    with pytest.raises(ha.Refusal):
        ha.hqp_edits(["hqplayer-set.log.on", name])


def test_one_key_asked_twice_is_refused(hqp):
    with pytest.raises(ha.Refusal, match="twice"):
        ha.hqp_edits(["hqplayer-set.log.on", "hqplayer-set.log.off"])
    with pytest.raises(ha.Refusal, match="twice"):
        ha.hqp_edits(["hqplayer-set.log.on.log.off"])


def test_a_batch_past_the_bound_is_refused_whole_on_both_sides():
    import host_channel
    every = {"start-mode": "0", "start-filter": "67", "start-filter1x": "67", "start-dither": "5",
             "start-samplerate": "768000", "start-oversampling": "78", "start-oversampling1x": "78",
             "start-modulator": "25", "start-bitrate": "49152000", "dac-bits": "20", "multicore": "on",
             "short-buffer": "grayed", "auto-family": "grayed", "buffer-time": "250"}
    with pytest.raises(ValueError, match="too many"):
        host_channel.settings_name(every, start=True)
    name = "hqplayer-set" + "".join(f".{k}.{v}" for k, v in every.items())
    assert len(name) > ha.HQP_SET_MAX
    with pytest.raises(ha.Refusal, match="no request"):
        ha.hqp_edits([name])


def test_a_batch_is_one_name_its_settings_in_it(hqp):
    edits = ha.hqp_edits(["hqplayer-set.start-mode.0.start-filter.67.dac-bits.20"])
    assert [(key, value) for key, value, _ in edits] == [("dac-bits", "20"), ("start-filter", "67"),
                                                        ("start-mode", "0")]


def test_a_batch_left_while_a_run_drains_is_taken_whole_by_the_next(checkout, monkeypatch):
    """The node leaves a batch at any moment, a run of the agent's perhaps
    draining: it is one name, made in one open, so this run lists it or does
    not — never a part (HQP-HERE-2 O1; the race the several names a batch
    lost: start-mode taken alone, its filters at the next run)."""
    import os
    import threading
    requests = checkout / "run" / "requests"
    (requests / "hqplayer-start").write_text("")
    batch = "hqplayer-set.start-mode.0.start-filter.67.start-filter1x.67.start-dither.5.start-samplerate.768000"
    listed, made = threading.Event(), threading.Event()
    remove = ha._remove_tree

    def drains_while_the_node_asks(dir_fd, name, depth, budget):
        listed.set()                    # the run has listed the folder: the node's request comes now
        made.wait(5)
        return remove(dir_fd, name, depth, budget)

    def node():
        listed.wait(5)
        fd = os.open(requests / batch, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        made.set()

    monkeypatch.setattr(ha, "_remove_tree", drains_while_the_node_asks)
    asker = threading.Thread(target=node)
    asker.start()
    settings = []
    asked, left = ha.drain(checkout, settings)
    asker.join(5)
    assert asked == ["hqplayer-start"] and settings == [] and left == 1
    monkeypatch.setattr(ha, "_remove_tree", remove)
    asked, left = ha.drain(checkout, settings)
    assert asked == ["hqplayer-set"] and settings == [batch] and left == 0
    assert [(k, v) for k, v, _ in ha.hqp_edits(settings)] == [
        ("start-dither", "5"), ("start-filter", "67"), ("start-filter1x", "67"), ("start-mode", "0"),
        ("start-samplerate", "768000")]


def test_the_device_is_a_card_this_machine_has_by_its_name(hqp):
    (_, _, edits), = ha.hqp_edits(["hqplayer-set.alsa-device.Standa-0"])
    assert [(e.element, e.attribute, e.value) for e in edits] == [
        ("engine", "type", "alsa"), ("alsa", "device", "hw:CARD=Standa,DEV=0")]
    with pytest.raises(ha.Refusal, match="no sound card"):
        ha.hqp_edits(["hqplayer-set.alsa-device.Loopback-0"])


def test_the_kernels_list_of_cards_is_read_by_id_and_name(hqp):
    assert ha.alsa_cards() == [{"id": "vc4hdmi0", "name": "vc4-hdmi - vc4-hdmi-0"},
                               {"id": "Standa", "name": "USB-Audio - Cyan 2"}]


# Each key as the lab's HQPlayer 6.3.0 kept it, file → window and back at its exit (HQP-HERE-2 § 2.4–2.5)
@pytest.mark.parametrize("key, value, element, attribute, written", [
    ("dac-bits", "20", "alsa", "dac_bits", "20"),
    ("dac-bits", "8", "alsa", "dac_bits", "8"),
    ("sdm-pack", "dop", "alsa", "pack_sdm", "1"),
    ("buffer-time", "250", "alsa", "period_time", "250"),
    ("short-buffer", "on", "engine", "short_buffer", "2"),
    ("short-buffer", "grayed", "engine", "short_buffer", "1"),
    ("short-buffer", "off", "engine", "short_buffer", "0"),
    ("quick-pause", "on", "engine", "quick_pause", "1"),
    ("dsd-6db", "on", "engine", "dsd_6db", "1"),
    ("multicore", "off", "engine", "multicore", "0"),
    ("blocks", "16", "engine", "nblocks", "16"),
])
def test_each_key_writes_the_attribute_and_value_hqplayer_keeps(key, value, element, attribute, written):
    xml = PI_XML.replace(' type="alsa"', ' multicore="1" nblocks="0" quick_pause="0" dsd_6db="0" '
                                         'short_buffer="1" type="alsa"')
    after = ha._apply(xml, "xml", ha.HQP_SETTINGS[key][value])
    tag = re.search(rf"<{element}\s[^>]*>", after).group(0)
    assert f' {attribute}="{written}"' in tag
    assert len(after) - len(xml) == len(written) - len(re.search(rf'<{element}\s[^>]*?\s{attribute}="([^"]*)"',
                                                                  xml).group(1))


def test_a_start_setting_is_written_in_defaults_and_added_where_the_file_has_none():
    (_, _, start), = ha.hqp_edits(["hqplayer-set.start-filter1x.67"])
    after = ha._apply(PI_XML, "xml", start)
    assert '<defaults bitrate="49152000" filter="40" mode="-1" samplerate="768000" filter1x="67"/>' in after
    (_, _, mode), = ha.hqp_edits(["hqplayer-set.start-mode.0"])
    assert ha._apply(PI_XML, "xml", mode) == PI_XML.replace('mode="-1"', 'mode="0"')
    with pytest.raises(ha.Refusal, match="HQPlayer's lists"):
        ha.hqp_edits(["hqplayer-set.start-samplerate.44"])


def test_a_combination_hqplayer_stops_to_ask_about_is_never_written(checkout, hqp):
    """HQPlayer 6.3 asks in a box, its port closed, about Adaptive rate with
    SDM as the default mode and the output's 48k DSD off (HQP-HERE-2 § 2.5):
    a screenless machine could not answer it."""
    sdm = PI_XML.replace('mode="-1"', 'mode="1"')
    (hqp["folder"] / "settings.xml").write_text(sdm)
    with pytest.raises(ha.Refusal, match="stops to ask about: Adaptive rate with SDM"):
        ha.verb_hqplayer_set({}, 100.0, checkout, names=["hqplayer-set.dsd-48k.off"])
    (hqp["folder"] / "settings.xml").write_text(PI_XML.replace('any_dsd="1"', 'any_dsd="0"'))
    with pytest.raises(ha.Refusal, match="48k sources may then be unplayable"):
        ha.verb_hqplayer_set({}, 100.0, checkout, names=["hqplayer-set.start-mode.1"])
    assert hqp["calls"] == []
    # one the file holds already does not stop another setting
    (hqp["folder"] / "settings.xml").write_text(sdm.replace('any_dsd="1"', 'any_dsd="0"'))
    assert ha.verb_hqplayer_set({}, 100.0, checkout, names=["hqplayer-set.log.on"])[0] == "done"
    # an output's 48k DSD not said is taken as off
    assert ha.hqp_conflicts(sdm.replace(' any_dsd="1"', "")) != []
    # nor where Adaptive rate is off
    assert ha.hqp_conflicts(sdm.replace('any_dsd="1"', 'any_dsd="0"').replace('adaptive_rate="1"',
                                                                             'adaptive_rate="0"')) == []


def test_a_start_that_does_not_answer_says_hqplayer_may_wait_on_its_own_screen(checkout, hqp, monkeypatch):
    monkeypatch.setattr(ha, "hqp_wait_answering", lambda *a, **k: False)
    hqp["unit"]["ActiveState"] = "inactive"
    outcome, detail, _, _ = ha.verb_hqplayer_start({}, 100.0, checkout)
    assert "waiting on a question on its own screen" in detail
    hqp["unit"]["ActiveState"] = "active"
    outcome, detail, _, _ = ha.verb_hqplayer_set({}, 100.0, checkout, names=["hqplayer-set.log.on"])
    assert outcome == "failed" and detail.startswith("HQPlayer did not start (HQPlayer did not answer within 20 s — "
                                                     "it may be waiting on a question on its own screen)")


def test_the_next_exit_after_a_write_says_what_it_kept(checkout, hqp, monkeypatch):
    state = {}
    assert ha.verb_hqplayer_set(state, 100.0, checkout,
                                names=["hqplayer-set.start-filter.67", "hqplayer-set.dac-bits.20"])[0] == "done"
    assert state["hqplayer_wrote"] == {"start-filter": "67", "dac-bits": "20"}
    systemctl = ha._systemctl

    def exit_drops(*args, timeout=120):
        done = systemctl(*args, timeout=timeout)
        if args[0] == "restart":        # this exit wrote its own defaults over one of them
            path = hqp["folder"] / "settings.xml"
            path.write_text(path.read_text().replace('filter="67"', 'filter="40"'))
        return done

    # a later write adds its keys to those still unchecked
    assert ha.verb_hqplayer_set(state, 200.0, checkout, names=["hqplayer-set.log.on"])[0] == "done"
    assert state["hqplayer_wrote"] == {"start-filter": "67", "dac-bits": "20", "log": "on"}
    monkeypatch.setattr(ha, "_systemctl", exit_drops)
    outcome, detail, _, _ = ha.verb_hqplayer_restart(state, 300.0, checkout)
    assert outcome == "done" and "its exit did not keep start-filter 67 (now 40)" in detail
    assert "hqplayer_wrote" not in state
    outcome, detail, _, _ = ha.verb_hqplayer_restart(state, 400.0, checkout)
    assert "its exit" not in detail
    # a stop of an HQPlayer that was not running: no exit to judge, the record stays
    monkeypatch.setattr(ha, "_systemctl", systemctl)
    assert ha.verb_hqplayer_set(state, 500.0, checkout, names=["hqplayer-set.log.off"])[0] == "done"
    hqp["unit"]["ActiveState"] = "inactive"
    outcome, detail, _, _ = ha.verb_hqplayer_stop(state, 600.0, checkout)
    assert "its exit" not in detail and state["hqplayer_wrote"] == {"log": "off"}


# -- the files -------------------------------------------------------------------

def test_an_edit_changes_the_one_attribute_and_every_other_byte_stays():
    edits = ha.hqp_edits.__globals__["HQP_SETTINGS"]["log"]["on"]
    after = ha._apply(PI_XML, "xml", edits)
    assert after == PI_XML.replace('<log enabled="0"/>', '<log enabled="1"/>')
    after = ha._apply(PI_XML, "xml", ha.HQP_SETTINGS["auto-family"]["off"])
    assert after == PI_XML.replace('adaptive_rate="1" auto_family="1"', 'adaptive_rate="0" auto_family="0"')
    conf = ha._apply(CONF, "conf", ha.HQP_SETTINGS["network"]["off"])
    assert conf == CONF.replace("[MainWindow]\nnetwork=true", "[MainWindow]\nnetwork=false")


def test_a_setting_this_hqplayer_does_not_keep_there_is_refused():
    with pytest.raises(ha.Refusal, match="does not keep"):
        ha._apply(PI_XML.replace(' direct_sdm="0"', ""), "xml", ha.HQP_SETTINGS["direct-sdm"]["on"])
    with pytest.raises(ha.Refusal, match="does not keep"):
        ha._apply("[MainWindow]\nvolume=1\n", "conf", ha.HQP_SETTINGS["network"]["on"])
    two = PI_XML.replace("<log enabled=\"0\"/>", "<log enabled=\"0\"/><log enabled=\"1\"/>")
    with pytest.raises(ha.Refusal):
        ha._apply(two, "xml", ha.HQP_SETTINGS["log"]["on"])


def test_the_settings_are_read_in_the_allowlists_words(hqp):
    found = ha.hqp_settings(hqp["record"])
    assert found == {"auto-family": "on", "direct-sdm": "off", "log": "off", "network": "on",
                     "dac-bits": "0", "dsd-48k": "on", "sdm-pack": "none", "buffer-time": "0",
                     "short-buffer": None, "quick-pause": None, "dsd-6db": None, "multicore": None, "blocks": None,
                     "alsa-device": "Standa-0", "output": "alsa", "cuda": "0",
                     "start-mode": "-1", "start-filter": "40", "start-filter1x": None, "start-dither": None,
                     "start-samplerate": "768000", "start-oversampling": None, "start-oversampling1x": None,
                     "start-modulator": None, "start-bitrate": "49152000"}


# -- the verbs -------------------------------------------------------------------

def test_a_setting_is_written_with_hqplayer_stopped_a_copy_kept_and_read_back(checkout, hqp):
    outcome, detail, _, report = ha.verb_hqplayer_set({}, 100.0, checkout,
                                                      names=["hqplayer-set.log.on", "hqplayer-set.network.off"])
    assert outcome == "done", detail
    calls = hqp["calls"]
    assert [c[0][0] for c in calls] == ["stop", "start"]
    # Untouched while HQPlayer ran; written before the start
    assert '<log enabled="0"/>' in calls[0][1] and '<log enabled="1"/>' in calls[1][1]
    assert "network=true" in calls[0][2] and "[MainWindow]\nnetwork=false" in calls[1][2]
    assert (hqp["folder"] / "settings.xml").read_text() == PI_XML.replace('enabled="0"', 'enabled="1"')
    assert oct((hqp["folder"] / "settings.xml").stat().st_mode & 0o777) == "0o600"
    copies = sorted(hqp["folder"].glob("settings.xml.sautium-*"))
    assert len(copies) == 1 and copies[0].read_text() == PI_XML
    assert json.loads(report)["settings"]["log"] == "on"


def test_a_start_that_does_not_answer_puts_the_copies_back(checkout, hqp, monkeypatch):
    answers = iter([False, True])
    monkeypatch.setattr(ha, "hqp_wait_answering", lambda *a, **k: next(answers))
    outcome, detail, _, _ = ha.verb_hqplayer_set({}, 100.0, checkout, names=["hqplayer-set.dac-bits.24"])
    assert outcome == "failed" and "previous settings are back" in detail
    assert (hqp["folder"] / "settings.xml").read_text() == PI_XML
    # Stopped before its files went back, started after
    assert [c[0][0] for c in hqp["calls"]] == ["stop", "start", "stop", "start"]
    assert 'dac_bits="24"' in hqp["calls"][2][1] and 'dac_bits="0"' in hqp["calls"][3][1]


def test_a_refused_setting_stops_nothing(checkout, hqp):
    with pytest.raises(ha.Refusal):
        ha.verb_hqplayer_set({}, 100.0, checkout, names=["hqplayer-set.alsa-device.Nope-0"])
    assert hqp["calls"] == []


def test_the_unit_is_the_hosts_record_checked_against_systemd(checkout, hqp, tmp_path):
    hqp["unit"]["ExecStart"] = "{ path=/usr/bin/sh ; argv[]=/usr/bin/sh -c x ; }"
    with pytest.raises(ha.Refusal, match="no longer runs"):
        ha.verb_hqplayer_stop({}, 100.0, checkout)
    hqp["unit"]["LoadState"] = "not-found"
    with pytest.raises(ha.Refusal, match="not there any more") as gone:
        ha.verb_hqplayer_restart({}, 100.0, checkout)
    assert hqp["calls"] == []
    (checkout / "host" / "hqplayer.json").unlink()
    with pytest.raises(ha.Refusal) as unknown:
        ha.verb_hqplayer_start({}, 100.0, checkout)
    # B-303: what to run is said whole, in this checkout (the HQPlayer screen shows it)
    assert gone.value.detail.endswith(f": run cd {checkout} && ./sautium hqplayer again")
    assert unknown.value.detail == ("Sautium does not know how HQPlayer runs here: "
                                    f"run cd {checkout} && ./sautium hqplayer")


@pytest.mark.parametrize("record", [
    {"unit": "../x.service"}, {"unit": "a.service; rm -rf /"}, {"binary": "/usr/bin/sh"},
    {"folder": "relative"}, {"unit": "hqplayer-desktop.timer"},
])
def test_a_record_not_of_the_setups_form_is_refused(checkout, hqp, record):
    (checkout / "host" / "hqplayer.json").write_text(json.dumps({**hqp["record"], **record}))
    with pytest.raises(ha.Refusal, match="not the setup's"):
        ha.hqp_record(checkout)


def test_a_stop_or_a_restart_has_a_floor_a_start_none(checkout, hqp):
    state = {}
    assert ha.verb_hqplayer_restart(state, 100.0, checkout)[0] == "done"
    assert ha.verb_hqplayer_stop(state, 110.0, checkout)[0] == "floor"
    assert ha.verb_hqplayer_start(state, 111.0, checkout)[0] == "done"
    assert ha.verb_hqplayer_stop(state, 131.0, checkout)[0] == "done"
    assert [c[0][0] for c in hqp["calls"]] == ["restart", "start", "stop"]


def test_a_stop_asked_with_a_start_is_the_last_word(checkout, hqp, monkeypatch):
    monkeypatch.setenv("SAUTIUM_HOST_STARTER_API", "1")
    for name in ("hqplayer-start", "hqplayer-stop", "hqplayer-set.log.on"):
        (checkout / "run" / "requests" / name).write_text("")
    said = []
    monkeypatch.setattr(ha, "answer", lambda verb, outcome, detail, *a, **k: said.append((verb, outcome)) or True)
    assert ha.run(checkout, "http://127.0.0.1:9", now=100.0, start_probe=lambda: None) == 0
    assert [c[0][0] for c in hqp["calls"]] == ["stop"]
    assert dict(said) == {"hqplayer-stop": "done", "hqplayer-start": "refused", "hqplayer-set": "refused"}


def test_a_setting_answers_a_start_asked_with_it(checkout, hqp, monkeypatch):
    monkeypatch.setenv("SAUTIUM_HOST_STARTER_API", "1")
    for name in ("hqplayer-restart", "hqplayer-set.log.on"):
        (checkout / "run" / "requests" / name).write_text("")
    said = []
    monkeypatch.setattr(ha, "answer", lambda verb, outcome, detail, *a, **k: said.append((verb, outcome)) or True)
    ha.run(checkout, "http://127.0.0.1:9", now=100.0, start_probe=lambda: None)
    assert [c[0][0] for c in hqp["calls"]] == ["stop", "start"]
    assert dict(said) == {"hqplayer-set": "done", "hqplayer-restart": "done"}


def test_a_refused_verb_still_says_what_the_host_sees(checkout, hqp, monkeypatch):
    monkeypatch.setenv("SAUTIUM_HOST_STARTER_API", "1")
    hqp["unit"]["LoadState"] = "not-found"
    (checkout / "run" / "requests" / "hqplayer-stop").write_text("")
    said = []
    monkeypatch.setattr(ha, "answer", lambda verb, outcome, detail, release, report, *a, **k:
                        said.append((verb, outcome, report)) or True)
    ha.run(checkout, "http://127.0.0.1:9", now=100.0, start_probe=lambda: None)
    (verb, outcome, report), = said
    assert outcome == "refused" and json.loads(report)["unit"]["loaded"] is False


def test_the_drain_takes_a_settings_name_as_its_verb(checkout):
    for name in ("hqplayer-set.log.on", "hqplayer-set", "hqplayer-set.x"):
        (checkout / "run" / "requests" / name).write_text("")
    settings = []
    asked, left = ha.drain(checkout, settings)
    assert asked == ["hqplayer-set"] and settings == ["hqplayer-set.log.on"] and left == 0


# -- HQPlayer's own word -------------------------------------------------------------

def _listener(reply):
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(4)

    def serve():
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            conn.recv(1024)
            if reply is not None:
                conn.sendall(reply)
            threading.Event().wait(1.5) if reply is None else None
            conn.close()

    threading.Thread(target=serve, daemon=True).start()
    return server


def test_hqplayer_answers_by_naming_a_product_on_loopback():
    server = _listener(b'<GetInfo name="pi" product="Signalyst HQPlayer Desktop" version="6.2.1"/>\n')
    try:
        assert ha.hqp_answers(server.getsockname()[1], wait=1.0)
    finally:
        server.close()
    silent = _listener(None)
    try:
        assert not ha.hqp_answers(silent.getsockname()[1], wait=0.5)
    finally:
        silent.close()


def test_after_a_start_the_wait_is_bounded():
    slept = []
    assert not ha.hqp_wait_answering(port=9, limit=1.0, sleep=slept.append)
    assert sum(slept) <= 1.0 and slept == sorted(slept)


# -- the node's ear for the DAC -----------------------------------------------------

def test_a_sound_card_event_is_read_the_cards_devices_are_not():
    import hqp_here
    add = b"add@/devices/platform/usb/sound/card3\0ACTION=add\0DEVPATH=/devices/platform/usb/sound/card3\0" \
          b"SUBSYSTEM=sound\0SEQNUM=1\0"
    assert hqp_here.parse_uevent(add) == ("add", "card3", "/devices/platform/usb/sound/card3")
    pcm = add.replace(b"card3", b"card3/pcmC3D0p")
    assert hqp_here.parse_uevent(pcm) is None
    usb = add.replace(b"SUBSYSTEM=sound", b"SUBSYSTEM=usb")
    assert hqp_here.parse_uevent(usb) is None


def test_hqplayers_dac_leaving_and_coming_back_is_said_and_another_card_is_not(tmp_path, monkeypatch):
    import hqp_here
    sysfs = tmp_path / "sys"
    (sysfs / "devices" / "usb" / "sound" / "card3").mkdir(parents=True)
    (sysfs / "devices" / "usb" / "sound" / "card3" / "id").write_text("Standa\n")
    (sysfs / "devices" / "hdmi" / "sound" / "card0").mkdir(parents=True)
    (sysfs / "devices" / "hdmi" / "sound" / "card0" / "id").write_text("vc4hdmi0\n")
    monkeypatch.setattr(hqp_here, "SYS", sysfs)
    monkeypatch.setattr(hqp_here, "hqplayer_device", lambda: "Standa")
    said, returned = [], []
    monkeypatch.setattr(hqp_here, "_said", lambda: said.append(1))
    monkeypatch.setattr(hqp_here, "_at_return", lambda: returned.append(1))
    monkeypatch.setattr(hqp_here, "_dac", hqp_here._Dac())
    hqp_here._dac.heard = True
    hqp_here.heard("add", "card0", "/devices/hdmi/sound/card0")
    assert said == []
    hqp_here.heard("add", "card3", "/devices/usb/sound/card3")     # plugged in: the screen's row
    assert said == [1] and hqp_here.dac_state()["present"] is True and returned == []
    hqp_here.heard("remove", "card0", "/devices/hdmi/sound/card0")
    assert said == [1]
    hqp_here.heard("remove", "card3", "/devices/usb/sound/card3")
    assert said == [1, 1] and hqp_here.dac_gone() is not None and hqp_here.dac_state()["present"] is False
    hqp_here.heard("add", "card3", "/devices/usb/sound/card3")
    threading.Event().wait(0.1)
    assert said == [1, 1, 1] and hqp_here.dac_gone() is None and returned == [1]


def test_at_the_return_a_silent_hqplayer_is_restarted_once(monkeypatch):
    import hqp_here
    monkeypatch.setattr(hqp_here, "_dac", hqp_here._Dac())
    asked = []
    monkeypatch.setattr(hqp_here, "ask_restart", lambda by_node: asked.append(by_node))
    monkeypatch.setattr(hqp_here.host_channel, "available", lambda: True)
    monkeypatch.setattr(hqp_here, "host_view", lambda: {"unit": {"loaded": True, "runs_hqplayer": True}})
    monkeypatch.setattr(hqp_here, "look", lambda: "running")
    hqp_here._at_return()
    assert asked == []
    monkeypatch.setattr(hqp_here, "look", lambda: "not_answering")
    hqp_here._at_return()
    hqp_here._at_return()               # the floor: once a return
    assert asked == [True]
    monkeypatch.setattr(hqp_here, "_dac", hqp_here._Dac())
    monkeypatch.setattr(hqp_here, "host_view", lambda: {"unit": None})
    hqp_here._at_return()
    assert asked == [True]


# -- the console setup ------------------------------------------------------------

def test_the_unit_the_setup_makes_runs_hqplayer_with_no_display_and_its_cap():
    setup = _load(REPO / "scripts" / "setup.py", "sautium_setup_hqp")
    text = setup.hqp_unit_text("/usr/bin/hqplayer6desktop", "10G")
    assert "Environment=QT_QPA_PLATFORM=offscreen" in text and "UMask=0077" in text
    assert "ExecStart=/usr/bin/hqplayer6desktop\n" in text and "MemoryMax=10G\nMemorySwapMax=0\n" in text
    assert "Restart=on-failure" in text and "WantedBy=default.target" in text
    assert "MemoryMax" not in setup.hqp_unit_text("/usr/bin/hqplayer6desktop", None)
    machine_tier = _load(REPO / "desktop" / "machine_tier.py", "machine_tier_hqp")
    assert [machine_tier.hqplayer_memory(g) for g in (15.8, 7.6, 3.7)] == ["10G", "4G", None]


def test_the_setup_finds_the_users_units_that_run_hqplayer():
    setup = _load(REPO / "scripts" / "setup.py", "sautium_setup_hqp2")
    shown = setup.parse_show("Id=hqplayer-desktop.service\nExecStart={ path=/usr/bin/hqplayer6desktop ; "
                             "argv[]=/usr/bin/hqplayer6desktop ; }\nUnitFileState=disabled\nActiveState=active\n\n"
                             "Id=other.service\nExecStart={ path=/usr/bin/python3 ; }\n")
    assert [u["Id"] for u in shown] == ["hqplayer-desktop.service", "other.service"]
    assert setup.HQP_RUNS.search(shown[0]["ExecStart"]).group(1) == "/usr/bin/hqplayer6desktop"
    assert setup.HQP_RUNS.search(shown[1]["ExecStart"]) is None
    # The agent takes what the setup records
    assert ha.HQP_BINARY.fullmatch("/usr/bin/hqplayer6desktop") and ha.HQP_UNIT.fullmatch(setup.HQP_UNIT_MADE)


# -- review round 1's cases ------------------------------------------------------

def test_a_settings_file_is_read_after_the_stop_what_the_exit_wrote_kept(checkout, hqp, monkeypatch):
    systemctl = ha._systemctl

    def exit_writes(*args, timeout=120):
        done = systemctl(*args, timeout=timeout)
        if args[0] == "stop":           # HQPlayer's exit writes its own state as it goes
            path = hqp["folder"] / "settings.xml"
            path.write_text(path.read_text().replace('filter="40"', 'filter="41"'))
        return done

    monkeypatch.setattr(ha, "_systemctl", exit_writes)
    assert ha.verb_hqplayer_set({}, 100.0, checkout, names=["hqplayer-set.log.on"])[0] == "done"
    text = (hqp["folder"] / "settings.xml").read_text()
    assert 'filter="41"' in text and '<log enabled="1"/>' in text


def test_a_rollback_whose_stop_fails_writes_nothing_under_a_running_hqplayer(checkout, hqp, monkeypatch):
    monkeypatch.setattr(ha, "hqp_wait_answering", lambda *a, **k: False)
    systemctl, stops = ha._systemctl, []

    def second_stop_fails(*args, timeout=120):
        done = systemctl(*args, timeout=timeout)
        if args[0] == "stop":
            stops.append(1)
            if len(stops) == 2:
                hqp["unit"]["ActiveState"] = "active"
                done.returncode = 1
        return done

    monkeypatch.setattr(ha, "_systemctl", second_stop_fails)
    outcome, detail, _, _ = ha.verb_hqplayer_set({}, 100.0, checkout, names=["hqplayer-set.log.on"])
    assert outcome == "failed" and "did not stop" in detail and "copies are beside" in detail
    assert '<log enabled="1"/>' in (hqp["folder"] / "settings.xml").read_text()


def test_a_refused_setting_does_not_swallow_a_restart_asked_with_it(checkout, hqp, monkeypatch):
    monkeypatch.setenv("SAUTIUM_HOST_STARTER_API", "1")
    for name in ("hqplayer-restart", "hqplayer-set.alsa-device.Gone-0"):
        (checkout / "run" / "requests" / name).write_text("")
    said = []
    monkeypatch.setattr(ha, "answer", lambda verb, outcome, detail, *a, **k: said.append((verb, outcome)) or True)
    ha.run(checkout, "http://127.0.0.1:9", now=100.0, start_probe=lambda: None)
    assert dict(said) == {"hqplayer-set": "refused", "hqplayer-restart": "done"}
    assert [c[0][0] for c in hqp["calls"]] == ["restart"]


def test_the_copies_kept_are_the_newest_three_and_crlf_stays(checkout, hqp):
    path = hqp["folder"] / "settings.xml"
    path.write_bytes(PI_XML.replace("\n", "\r\n").encode())
    for n, value in enumerate(("on", "off", "on", "off")):
        assert ha.verb_hqplayer_set({}, 100.0 + 60 * n, checkout, names=[f"hqplayer-set.log.{value}"])[0] == "done"
    assert len(list(hqp["folder"].glob("settings.xml.sautium-*"))) == 3
    assert path.read_bytes() == PI_XML.replace("\n", "\r\n").encode()


def test_the_setup_leaves_a_request_without_following_a_link(tmp_path, monkeypatch):
    setup = _load(REPO / "scripts" / "setup.py", "sautium_setup_hqp3")
    root = tmp_path / "co"
    (root / "run" / "requests").mkdir(parents=True)
    victim = tmp_path / "victim"
    (root / "run" / "requests" / "hqplayer").symlink_to(victim)
    monkeypatch.setattr(setup, "ROOT", root)
    setup.hqp_leave("hqplayer", "hqplayer-set.log.on")
    assert not victim.exists()
    assert (root / "run" / "requests" / "hqplayer-set.log.on").is_file()


class _Link:
    def __init__(self, why=None, raises=None, build=None, unreachable=""):
        self.why, self.raises, self.unreachable_why = why, raises, unreachable
        self.build = type("B", (), {"state": build})()

    def probe(self):
        if self.raises:
            raise self.raises
        return self.why


@pytest.mark.parametrize("link,unit,said", [
    (_Link(), None, "running"),
    (_Link(why="Cannot connect to HQPlayer at 127.0.0.1:4321",
           unreachable="connect to 127.0.0.1:4321: [Errno 111] Connection refused"), None, "stopped"),
    (_Link(why="HQPlayer at 127.0.0.1:4321 unreachable (circuit open)",
           unreachable="connect to 127.0.0.1:4321: [Errno 111] Connection refused"), None, "stopped"),
    (_Link(why="Cannot connect to HQPlayer at 127.0.0.1:4321",
           unreachable="connect to 127.0.0.1:4321: timed out"), None, "not_answering"),
    (_Link(why="Cannot connect to HQPlayer at 127.0.0.1:4321", unreachable="timed out"), "inactive", "stopped"),
    ("not_answering", None, "not_answering"),
    ("building", None, "building"),
    ("unfinished", None, "not_answering"),
])
def test_hqplayers_own_word_is_read_by_the_dials_reason(monkeypatch, link, unit, said):
    import hqp_here
    from playback import hqp_link
    if link == "not_answering":
        link = _Link(raises=hqp_link.NotAnswering())
    elif link in ("building", "unfinished"):
        link = _Link(raises=hqp_link.Building.__new__(hqp_link.Building),
                     build={"silent": True, "unfinished": link == "unfinished"})
    monkeypatch.setattr(hqp_here, "here", lambda: ("127.0.0.1", 4321))
    monkeypatch.setattr(hqp_link, "link_for", lambda host, port: link)
    monkeypatch.setattr(hqp_here.host_channel, "available", lambda: unit is not None)
    monkeypatch.setattr(hqp_here, "host_view", lambda: {"unit": {"active": unit}})
    assert hqp_here.look() == said


def test_the_kernels_events_are_bound_at_a_port_the_kernel_picks(monkeypatch):
    import hqp_here
    bound = []

    class Sock:
        def __init__(self, *a):
            pass

        def bind(self, address):
            bound.append(address)

    class NoThread:
        def __init__(self, *a, **k):
            pass

        def start(self):
            pass

    monkeypatch.setattr(hqp_here.threading, "Thread", NoThread)
    monkeypatch.setattr(hqp_here.host_channel, "available", lambda: True)
    monkeypatch.setattr(hqp_here.socket, "socket", Sock)
    monkeypatch.setattr(hqp_here, "_read_cards", lambda: None)
    monkeypatch.setattr(hqp_here, "_dac", hqp_here._Dac())
    if not hasattr(hqp_here.socket, "AF_NETLINK"):
        pytest.skip("no netlink here")
    assert hqp_here.start()
    assert bound == [(0, 1)]


def test_a_burst_the_socket_could_not_hold_reads_the_cards_again(monkeypatch):
    import errno
    import hqp_here
    reads, calls = [], iter([OSError(errno.ENOBUFS, "No buffer space"), OSError(9, "closed")])

    class Sock:
        def recv(self, n):
            raise next(calls)

    monkeypatch.setattr(hqp_here, "_read_cards", lambda: reads.append(1))
    monkeypatch.setattr(hqp_here, "_dac", hqp_here._Dac())
    hqp_here._watch(Sock())
    assert reads == [1]


def test_a_dac_away_at_the_start_is_said_and_another_card_pointed_at_ends_it(tmp_path, monkeypatch):
    import hqp_here
    (tmp_path / "class" / "sound").mkdir(parents=True)
    monkeypatch.setattr(hqp_here, "SYS", tmp_path)
    device = ["Standa"]
    monkeypatch.setattr(hqp_here, "hqplayer_device", lambda: device[0])
    monkeypatch.setattr(hqp_here, "_said", lambda: None)
    monkeypatch.setattr(hqp_here, "_dac", hqp_here._Dac())
    hqp_here._dac.heard = True
    hqp_here._read_cards()
    assert hqp_here.dac_gone() is not None
    device[0] = "Other"
    assert hqp_here.dac_gone() is None


# -- review round 2's cases ------------------------------------------------------

def test_an_hqplayer_verbs_failure_does_not_hold_the_starters_update(checkout, hqp, monkeypatch):
    monkeypatch.setenv("SAUTIUM_HOST_STARTER_API", "1")
    monkeypatch.setattr(ha, "hqp_wait_answering", lambda *a, **k: False)
    (checkout / "run" / "requests" / "hqplayer-set.log.on").write_text("")
    monkeypatch.setattr(ha, "answer", lambda *a, **k: True)
    ha.run(checkout, "http://127.0.0.1:9", now=100.0, start_probe=lambda: None)
    assert not ha.load_state(checkout).get("failed_since_installed")


def test_a_setting_never_starts_an_hqplayer_someone_stopped(checkout, hqp):
    hqp["unit"]["ActiveState"] = "inactive"
    outcome, detail, _, _ = ha.verb_hqplayer_set({}, 100.0, checkout, names=["hqplayer-set.log.on"])
    assert outcome == "done" and "next start" in detail
    assert hqp["calls"] == [] and '<log enabled="1"/>' in (hqp["folder"] / "settings.xml").read_text()


def test_a_setting_that_changes_nothing_restarts_nothing(checkout, hqp):
    outcome, detail, _, _ = ha.verb_hqplayer_set({}, 100.0, checkout, names=["hqplayer-set.log.off"])
    assert outcome == "done" and "already" in detail and hqp["calls"] == []
    assert list(hqp["folder"].glob("settings.xml.sautium-*")) == []


def test_a_unit_that_wraps_hqplayer_runs_it():
    binary = "/usr/bin/hqplayer6desktop"
    assert ha._runs({"ExecStart": f"{{ path={binary} ; argv[]={binary} ; }}"}, binary)
    assert ha._runs({"ExecStart": f"{{ path=/usr/bin/xvfb-run ; argv[]=/usr/bin/xvfb-run -a {binary} ; }}"}, binary)
    assert not ha._runs({"ExecStart": "{ path=/usr/bin/sh ; argv[]=/usr/bin/sh -c x ; }"}, binary)
    setup = _load(REPO / "scripts" / "setup.py", "sautium_setup_hqp4")
    found = setup.HQP_RUNS.search(f"{{ path=/usr/bin/xvfb-run ; argv[]=/usr/bin/xvfb-run -a {binary} ; }}")
    assert found and found.group(1) == binary


def test_the_hosts_view_is_the_newest_reading_not_the_newest_answer(monkeypatch):
    import hqp_here
    old = json.dumps({"v": 1, "at": 100.0, "unit": {"active": "inactive"}})
    new = json.dumps({"v": 1, "at": 200.0, "unit": {"active": "active"}})
    import db_pool
    monkeypatch.setattr(db_pool, "db_query", lambda *a, **k: [{"report": new}, {"report": old}], raising=False)
    monkeypatch.setitem(sys.modules, "db_pool", db_pool)
    view = hqp_here.host_view()
    assert view["unit"]["active"] == "active"
