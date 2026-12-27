"""The node's own sound card that goes while it plays (B-600): unplugged,
switched off, taken by another app. PortAudio says it in more ways than one,
one of them silence (playback.local.engine); each stops playback at the second
it reached, and the next Play starts there, on that card and no other.

PortAudio here is a stand-in, and so is the card: no sound device is opened,
nothing is decoded, and the clock is the test's."""

import html
import logging
import subprocess
import sys
import threading
import time
import types

import numpy as np
import pytest

from tests.conftest import REPO_ROOT

if str(REPO_ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "backend"))

pytest.importorskip("sqlalchemy")
from playback.base import SlotPlays  # noqa: E402
from playback.local import devices  # noqa: E402
from playback.local import engine as engine_mod  # noqa: E402
from playback.local.backend import LocalBackend  # noqa: E402
from playback.manager import OutputDown, PlaybackManager  # noqa: E402
from playback.queue import QueueItem  # noqa: E402

RATE, LENGTH = 1000, 200.0
WASAPI, SPEAKERS, DAC = "Windows WASAPI", "Speakers (Realtek)", "Speakers (USB DAC)"
DAC_ID = f"{WASAPI}::{DAC}"


class Card:
    """One card as it is plugged in: back again, it is another one."""

    def __init__(self, name):
        self.name = name


class Stream:
    """A PortAudio stream over one card. How it ends when the card goes is the
    host API's: `says` — its finished callback comes at once (WASAPI) or never
    (ASIO, which stops calling and stays "active")."""

    def __init__(self, audio, card, *, samplerate, channels, callback, finished_callback=None, **_kw):
        self.audio, self.card, self.channels = audio, card, channels
        self.callback, self.finished = callback, finished_callback
        self.running = self.closed = False

    def start(self):
        self.audio.log.append("start")
        if self.audio.refuses_start:
            raise RuntimeError("Error starting stream")
        self.running = True
        if self.card not in self.audio.hardware:
            self.over()             # WASAPI: it starts, and its thread ends before it asks for audio

    def over(self):
        if self.audio.says:
            self.running = False
            self.finished()

    def _end(self, word):
        self.audio.log.append(word)
        if self.running:
            self.running = False
            self.finished()         # PortAudio's own: a stop of ours is told as any end

    def stop(self, ignore_errors=True):
        self._end("stop")

    def abort(self, ignore_errors=True):
        self._end("abort")

    def close(self, ignore_errors=True):
        self.audio.log.append("close")
        self.closed = True
        if self.audio.refuses_close and not ignore_errors:
            raise RuntimeError("Error closing stream")

    def ask(self, seconds):
        """The card asks for that much audio."""
        frames = int(seconds * RATE)
        out = np.zeros((frames, self.channels), dtype=np.int32)
        try:
            self.callback(out, frames, None, types.SimpleNamespace(output_underflow=False))
        except self.audio.CallbackStop:
            self.running = False
            self.finished()


class Audio:
    """sounddevice over PortAudio: the devices are listed once, as the library
    starts, and an index is good for that list alone."""

    api = WASAPI

    class CallbackStop(Exception):
        pass

    def __init__(self, *names):
        self.hardware = [Card(n) for n in names]
        self.default = names[0]
        self.says, self.refuses_start, self.refuses_close, self.busy = True, False, False, False
        self.log, self.streams, self.looks = [], [], 0
        self._initialize()

    def _terminate(self):
        self.listed = None

    def _initialize(self):
        self.listed, self.listed_default = list(self.hardware), self.default
        self.looks += 1

    def unplug(self, name):
        gone = next(c for c in self.hardware if c.name == name)
        self.hardware.remove(gone)
        self.default = self.hardware[0].name if self.hardware else None
        for s in self.streams:
            if s.card is gone and s.running:
                s.over()

    def plug(self, name, at=0):
        self.hardware.insert(at, Card(name))

    def query_hostapis(self, index=None):
        names = [c.name for c in self.listed]
        api = {"name": self.api, "default_output_device":
               names.index(self.listed_default) if self.listed_default in names else -1}
        return (api,) if index is None else api

    def query_devices(self, index=None):
        rows = [{"name": c.name, "hostapi": 0, "max_output_channels": 2, "default_samplerate": 48000.0}
                for c in self.listed]
        return rows if index is None else rows[index]

    @staticmethod
    def WasapiSettings(**kw):
        return kw

    def RawOutputStream(self, *, device, **kw):
        card = self.listed[device]
        if card not in self.hardware:
            raise RuntimeError("Error opening RawOutputStream: Insufficient memory [PaErrorCode -9992]")
        if self.busy:
            raise RuntimeError("Error opening RawOutputStream: Device unavailable [PaErrorCode -9985]")
        assert devices.pa_lock._is_owned(), "opened outside the lock its index was read under"
        self.streams.append(Stream(self, card, **kw))
        return self.streams[-1]


class Rig:
    """The node's own output in a node: the real manager, backend and engine,
    the engine's loop turned by hand."""

    def __init__(self, monkeypatch, device_id):
        self.audio = Audio(SPEAKERS, DAC)
        self.now, self.rates, self.lengths, self.said = 1000.0, {}, {}, []
        monkeypatch.setattr(engine_mod, "sd", self.audio)
        monkeypatch.setattr(devices, "sd", self.audio)
        monkeypatch.setattr(devices, "_reinit_survives_elsewhere", lambda: True)
        monkeypatch.setattr(devices, "_open_streams", 0)
        monkeypatch.setattr(devices, "_stale", False)
        monkeypatch.setattr(engine_mod, "time", types.SimpleNamespace(
            monotonic=lambda: self.now, sleep=lambda s: setattr(self, "now", self.now + s)))
        monkeypatch.setattr(engine_mod, "_probe", lambda src: (self.rates.get(src, RATE), 2, LENGTH))
        self.mgr = PlaybackManager()
        monkeypatch.setattr(self.mgr, "_schedule_persist", lambda: None)
        monkeypatch.setattr(self.mgr.lane, "maintain", lambda: None)
        self.items = [QueueItem(track_id=f"t{n}", media_file_id=n, title=f"T{n}", artist="A",
                                source={"kind": "file", "path": f"/music/{n}.flac", "format": "FLAC"},
                                duration_seconds=LENGTH) for n in range(1, 5)]
        self.mgr.queue.replace(list(self.items))
        self.mgr.subscribe_status(lambda st, _item: self.said.append(st["state"]))
        self.b = LocalBackend(self._status, self.mgr.queue, device_id, exclusive=False)
        self.mgr._active, self.e = self.b, self.b._engine
        monkeypatch.setattr(self.e, "_spawn_ffmpeg", self._decode)
        self.e._looked = self.now

    def _status(self, backend, status):
        self.audio.log.append(status.state)
        self.mgr._on_backend_status(backend, status)

    def _decode(self, src, rate, channels, seek_to, **_kw):
        """What is left of the track, as much of it as the ring takes; one of
        `lengths` whole, and its decoder is done."""
        whole = self.lengths.get(src)
        self.e._ffmpeg = types.SimpleNamespace(poll=lambda: None if whole is None else 0, kill=lambda: None)
        self.e._pump_stop.clear()
        with self.e._written_lock:
            self.e._written_frames += self.e._ring.write(np.ones((int((whole or 8) * rate), channels), dtype=np.int32),
                                                         self.e._pump_stop)

    def tick(self, n=1, plays=0.0):
        """The loop's turns, a quarter of a second each: every word posted, the
        card asking for `plays` seconds in each, then the loop's own look."""
        for _ in range(n):
            self.now += 0.25
            if plays:
                self.stream.ask(plays)
            while not self.e._commands.empty():
                self.e._handle(self.e._commands.get())
                self.e._watch_card()
                self.e._advance()
            self.e._watch_card()
            self.e._advance()
            if self.e._state == "playing":
                self.e._emit_status()

    @property
    def stream(self):
        return self.audio.streams[-1]

    @property
    def st(self):
        return self.mgr.latest_status

    @property
    def opened(self):
        return [s.card.name for s in self.audio.streams]

    def at(self):
        return self.st["state"], self.st["track_index"], round(self.st["position"], 1)

    def play(self, slot=1, at=0.0, seconds=2.0):
        """That slot played from `at` for so long."""
        self.e.post("select", item=self.mgr.queue.item_at(slot), seconds=at)
        self.tick()
        self.tick(int(seconds * 4), plays=0.25)


@pytest.fixture
def settle(monkeypatch):
    import routers.settings as settings_router
    from playback import tracker
    monkeypatch.setattr(settings_router, "_read", lambda key: None)
    monkeypatch.setattr(tracker, "_lastfm_report", lambda *a, **k: True)
    monkeypatch.setattr(tracker, "_first_play_said", True)
    monkeypatch.setattr(tracker, "_play_session", None)
    monkeypatch.setattr(tracker, "_last_heard", None)
    listens = []
    monkeypatch.setattr(tracker, "_save_play_session",
                        lambda s: listens.append((s.track_id, round(s.max_position))))

    def written():
        assert tracker.written(10)
        out, listens[:] = list(listens), []
        return out
    return written


@pytest.fixture
def rig(monkeypatch, settle):
    return Rig(monkeypatch, DAC_ID)


def _gone(rig, slot, at):
    assert rig.at() == ("stopped", slot, at)
    assert rig.st["resume"] == {"index": slot, "position": pytest.approx(at)}
    assert rig.st["output_event"]["kind"] == "gone" and "error" not in rig.st


# -- a track shorter than what is buffered -------------------------------------------

@pytest.mark.parametrize("follows", ["at another rate", "a stream still to come"])
def test_a_short_track_before_one_that_waits_for_the_ring_is_shown_and_counted(rig, settle, follows):
    """It was in the ring whole, and the track after it parked, before it began:
    it sounded under the name of the one before, whose time ran past its end."""
    for n, seconds in ((1, 3.0), (2, 4.0)):
        rig.lengths[f"/music/{n}.flac"] = rig.items[n - 1].duration_seconds = seconds
    if follows == "at another rate":
        rig.rates["/music/3.flac"] = 2 * RATE
    else:
        rig.items[2].play = {"kind": "pending"}
    said = []
    rig.mgr.subscribe_status(lambda st, _item: said.append((st["track_index"], st["position"], st["length"])))
    rig.e.post("select", item=rig.mgr.queue.item_at(1), seconds=0.0)
    rig.tick()
    assert rig.e._pending_switch == 3
    rig.tick(12, plays=0.25)
    assert rig.at() == ("playing", 2, 0.0) and settle() == [("t1", 3)]
    rig.tick(16, plays=0.25)
    assert rig.at()[:2] == ("playing" if follows == "at another rate" else "loading", 3)
    assert settle() == [("t2", 4)]
    assert all(position <= length for _slot, position, length in said)


# -- the ways a card goes ------------------------------------------------------------

def test_a_card_unplugged_stops_playback_at_its_second(rig, caplog):
    rig.play(slot=2, at=60.0, seconds=3)
    assert rig.at() == ("playing", 2, 63.0) and rig.opened == [DAC]
    rig.audio.log.clear()
    with caplog.at_level(logging.WARNING):
        rig.audio.unplug(DAC)
        rig.tick()
    _gone(rig, 2, 63.0)
    # said before the stream is let go: its abort may wait on the dead card's thread
    assert rig.audio.log == ["stopped", "abort", "close"]
    assert [r.getMessage() for r in caplog.records] == [
        "the sound card is gone (the stream ended): stopped at slot 2, 63.0 s"]
    event = rig.st["output_event"]
    rig.tick(40)
    _gone(rig, 2, 63.0)
    assert rig.st["output_event"] == event and rig.opened == [DAC]      # nothing starts by itself


def test_a_card_that_says_nothing_as_it_goes_is_seen_by_its_silence(rig):
    """An ASIO driver stops calling, and PortAudio calls the stream active."""
    rig.audio.says = False
    rig.play(seconds=3)
    rig.audio.unplug(DAC)
    rig.tick(19)
    assert rig.at() == ("playing", 1, 3.0)
    rig.tick()
    _gone(rig, 1, 3.0)


def test_a_stream_declared_over_gives_silence_until_it_is_let_go(rig):
    """The stop is said first and the stream let go after it; an output unit
    that went on by itself would play what the ring holds on another card."""
    rig.play(slot=2, at=60.0, seconds=3)
    stream, heard = rig.stream, []

    def goes_on(st, _item):
        if st["state"] == "stopped":
            out = np.zeros((100, 2), dtype=np.int32)
            stream.callback(out, 100, None, types.SimpleNamespace(output_underflow=False))
            heard.append(bool(out.any()))
    rig.mgr.subscribe_status(goes_on)
    rig.audio.unplug(DAC)
    rig.tick()
    assert heard == [False]
    _gone(rig, 2, 63.0)


def test_a_machine_that_slept_and_a_card_slow_to_ask_again_are_no_loss(rig):
    rig.play(seconds=2)
    rig.now += 8 * 3600
    rig.tick(12)
    rig.tick(8, plays=0.25)
    rig.now += 60                   # the loop held up by a track that opens slowly
    rig.tick()
    rig.tick(4, plays=0.25)
    assert rig.at() == ("playing", 1, 5.0)


def test_what_we_stop_ourselves_is_no_loss(rig):
    """PortAudio tells our own stops as it tells a lost card's end."""
    rig.play(seconds=2)
    for words in (["pause"], ["play"], ["pause", "play"], ["pause", "play", "pause", "play"],
                  [("seek", 30.0)], ["pause", ("seek", 40.0)], ["play"], [("select", 3)], ["pause"], ["play"]):
        for w in words:
            kind, value = w if isinstance(w, tuple) else (w, None)
            rig.e.post(kind, **({"seconds": value} if kind == "seek" else {"item": rig.items[value - 1]} if value else {}))
        rig.tick(2)
        assert rig.st["state"] == ("paused" if words[-1] == "pause" or words[0] == "pause" and len(words) == 2
                                   and isinstance(words[1], tuple) else "playing"), words
        assert "output_event" not in rig.st, words
    rig.tick(4, plays=0.25)
    assert rig.at() == ("playing", 3, 1.0)
    rig.e.post("stop")
    rig.tick(2)
    assert rig.at() == ("stopped", 3, 0.0) and "resume" not in rig.st


def test_a_late_word_of_a_stream_let_go_is_of_nobodys(rig):
    rig.play()
    old = rig.stream
    rig.play(slot=2)
    old.finished()
    rig.tick()
    assert rig.st["state"] == "playing"


# -- a track's own end ------------------------------------------------------------------

def _tail(rig):
    """The last bytes of the queue's last track are in the ring."""
    rig.play(slot=4, seconds=7)
    rig.e._ffmpeg = types.SimpleNamespace(poll=lambda: 0, kill=lambda: None)
    rig.tick()
    assert rig.e._ring.closed


@pytest.mark.parametrize("told_first", [True, False])
def test_the_queues_end_is_no_loss(rig, told_first):
    """Whichever sees the drained ring first: the callback, whose stream then
    ends as a lost card's does, or the loop."""
    _tail(rig)
    if told_first:
        for _ in range(5):
            rig.stream.ask(0.25)
        assert rig.e._ring.ended and not rig.stream.running
    rig.tick(1 if told_first else 6, plays=0 if told_first else 0.25)
    assert rig.st["state"] == "stopped"
    assert "resume" not in rig.st and "output_event" not in rig.st


def test_a_track_queued_as_the_stream_ends_starts(rig):
    """The callback had ended the stream, and the loop had not looked yet: the
    tail was opened again under a stream that would ask for nothing more."""
    _tail(rig)
    for _ in range(5):
        rig.stream.ask(0.25)
    assert rig.e._ring.ended
    late = QueueItem(track_id="t5", media_file_id=5, title="T5", duration_seconds=LENGTH,
                     source={"kind": "file", "path": "/music/5.flac", "format": "FLAC"})
    rig.mgr.queue.append([late])
    commands, rig.e._commands = rig.e._commands, engine_mod.queue_lib.SimpleQueue()
    rig.e._handle(engine_mod.Command("resync"))
    rig.e._advance()
    assert (rig.e._state, rig.e._index) == ("playing", 5)
    rig.e._commands = commands      # the ended stream's word comes behind it
    rig.tick()
    rig.tick(4, plays=0.25)
    assert rig.at() == ("playing", 5, 1.0)


# -- the next Play -----------------------------------------------------------------------

def test_play_starts_there_once_the_card_is_back_wherever_it_is_listed(rig):
    rig.play(slot=2, at=60.0, seconds=3)
    rig.audio.unplug(DAC)
    rig.tick()
    rig.audio.plug(DAC, at=0)               # listed first now, where the speakers were
    assert rig.b.reachable() and rig.b.play()
    rig.tick()
    rig.tick(4, plays=0.25)
    assert rig.at() == ("playing", 2, 64.0) and rig.opened == [DAC, DAC]
    assert "output_event" not in rig.st and "resume" not in rig.st


def test_play_with_the_card_still_away_keeps_the_spot_and_opens_no_other(rig):
    rig.play(slot=2, at=60.0, seconds=3)
    rig.audio.unplug(DAC)
    rig.tick()
    first = rig.st["output_event"]["id"]
    assert not rig.b.reachable()
    rig.b.play()                            # past the gate, were it gone just after it
    rig.tick()
    _gone(rig, 2, 63.0)
    assert rig.st["output_event"]["id"] > first and rig.opened == [DAC]


@pytest.mark.parametrize("start_raises", [False, True])
@pytest.mark.parametrize("back", [True, False])
def test_a_card_that_went_while_paused(rig, start_raises, back):
    """Its stream is dead though the card may be back: a start of it is refused
    (Core Audio), or taken and over before it asks for audio (WASAPI)."""
    rig.play(slot=2, at=60.0, seconds=3)
    rig.e.post("pause")
    rig.tick()
    rig.audio.unplug(DAC)
    rig.tick(40)
    assert rig.at() == ("paused", 2, 63.0) and "output_event" not in rig.st
    if back:
        rig.audio.plug(DAC)
    dead = rig.stream
    if start_raises:
        def refused():
            raise RuntimeError("Error starting stream: Internal PortAudio error")
        dead.start = refused
    rig.e.post("play")
    rig.tick(2)
    if back:
        rig.tick(4, plays=0.25)
        assert rig.at() == ("playing", 2, 64.0) and rig.opened == [DAC, DAC]
    else:
        _gone(rig, 2, 63.0)
        assert rig.opened == [DAC]
    assert dead.closed


def test_a_card_that_went_and_came_back_while_nothing_played_opens(rig):
    """Nothing says it went: the list names it still, and opens nothing."""
    rig.audio.unplug(DAC)
    rig.audio.plug(DAC, at=1)
    rig.play(slot=1, seconds=1)
    assert rig.at() == ("playing", 1, 1.0) and rig.opened == [DAC]
    assert rig.audio.looks == 2


def test_a_card_switched_on_after_the_node_is_found(rig, monkeypatch):
    rig.audio.unplug(DAC)
    rig.audio._initialize()
    assert not rig.b.reachable()
    rig.audio.plug(DAC)
    assert rig.b.reachable()
    looks = rig.audio.looks
    assert rig.b.reachable() and rig.audio.looks == looks       # one listed is not looked for


def test_a_card_that_refuses_says_so_as_before_and_keeps_the_spot(rig):
    rig.play(slot=2, at=60.0, seconds=3)
    rig.audio.busy = True
    rig.e.post("seek", seconds=90.0)
    rig.tick()
    assert rig.at() == ("stopped", 2, 90.0) and rig.st["resume"] == {"index": 2, "position": 90.0}
    assert rig.st["error"].startswith("device open failed: ") and "output_event" not in rig.st
    rig.audio.busy = False
    rig.e.post("play")
    rig.tick()
    rig.tick(4, plays=0.25)
    assert rig.at() == ("playing", 2, 91.0) and "error" not in rig.st


def test_a_rate_the_card_has_not_is_said_with_no_look_for_devices(rig, monkeypatch):
    """Exclusive mode opens at the track's own rate alone. The card is there:
    a look would load every driver anew and find the same."""
    def refuses(**_kw):
        raise RuntimeError("Error opening RawOutputStream: Invalid sample rate [PaErrorCode -9997]", -9997)
    monkeypatch.setattr(rig.audio, "RawOutputStream", refuses)
    looks = rig.audio.looks
    rig.e.post("select", item=rig.mgr.queue.item_at(1))
    rig.tick()
    assert rig.at() == ("stopped", 1, 0.0) and "Invalid sample rate" in rig.st["error"]
    assert rig.audio.looks == looks


def test_a_start_that_fails_keeps_the_spot(rig):
    rig.audio.refuses_start = True
    rig.e.post("select", item=rig.mgr.queue.item_at(3))
    rig.tick()
    assert rig.at() == ("stopped", 3, 0.0) and rig.st["error"].startswith("device start failed: ")
    assert rig.stream.closed and devices._open_streams == 0


def test_the_systems_default_moves_nothing_by_itself(monkeypatch, settle):
    """"System default output": what plays is the card it was as Play was
    pressed. Gone in the gap between two rates, the next track does not come
    out of the speakers; the person's next Play is on the default of then."""
    rig = Rig(monkeypatch, None)
    rig.audio.default = DAC
    rig.audio._initialize()
    rig.rates["/music/2.flac"] = 2 * RATE
    rig.play(slot=1, seconds=7)
    assert rig.opened == [DAC]
    rig.e._ffmpeg = types.SimpleNamespace(poll=lambda: 0, kill=lambda: None)
    rig.tick()
    assert rig.e._pending_switch == 2
    rig.audio.says = False
    rig.audio.unplug(DAC)
    rig.e._ring.read_into(np.zeros((2 * RATE, 2), dtype=np.int32))      # its last second was in the card's hands
    rig.tick()
    _gone(rig, 2, 0.0)
    assert rig.opened == [DAC]
    rig.e.post("play")
    rig.tick()
    assert rig.st["state"] == "playing" and rig.opened == [DAC, SPEAKERS]


def test_the_default_card_that_went_while_nothing_played_is_the_default_no_more(monkeypatch, settle):
    """"System default output" names no card: the first Play after the default
    one was unplugged is on the default of now. The refused open of the card
    that went had named it as the one to look for."""
    rig = Rig(monkeypatch, None)
    rig.audio.default = DAC
    rig.audio._initialize()
    rig.audio.unplug(DAC)
    rig.play(slot=1, seconds=2)
    assert rig.at() == ("playing", 1, 2.0) and rig.opened == [SPEAKERS]


# -- the spot while it is held ------------------------------------------------------------

def _stays(rig, slot):
    """The slot is the one that plays, and no removal takes it: the card plays
    on, the queue stands."""
    held, at, streams = rig.mgr.queue.snapshot(), rig.at(), list(rig.audio.streams)
    with pytest.raises(SlotPlays):
        rig.mgr.remove(slot, held[slot - 1].track_id)
    rig.tick()
    assert (rig.mgr.queue.snapshot(), rig.at(), rig.audio.streams) == (held, at, streams)


@pytest.mark.parametrize("slot", [1, 2, 4], ids=["the first", "one amid the queue", "the last"])
@pytest.mark.parametrize("state", ["playing", "paused"])
def test_the_track_the_card_plays_or_is_paused_on_stays_in_the_queue(rig, settle, state, slot):
    """The owner's rule of 2026-12-27. Till then the engine skipped at once,
    and out of the queue's last track it started the one before it from 0:00.
    Its neighbours go, and its number alone moves."""
    rig.play(slot=slot, at=60.0, seconds=3)
    if state == "paused":
        rig.e.post("pause")
        rig.tick()
    _stays(rig, slot)
    assert rig.mgr.remove(slot - 1 if slot > 1 else 2)
    rig.tick()
    at = max(1, slot - 1)
    assert rig.at() == (state, at, 63.0) and rig.st["song"] == f"T{slot}" and rig.opened == [DAC]
    _stays(rig, at)
    assert settle() == []


def test_the_track_the_card_is_being_opened_for_stays_in_the_queue(rig, monkeypatch):
    """The engine reads the file it starts, seconds from a sleeping drive: the
    status still names the track before it. Neither goes, and a track played
    next goes behind the one that comes."""
    rig.play(slot=1, seconds=3)
    refused, read = [], engine_mod._probe

    def slowly(src):
        for slot in (3, 1):
            with pytest.raises(SlotPlays):
                rig.mgr.remove(slot)
            refused.append(slot)
        assert rig.mgr.remove(2)
        assert rig.mgr.append([QueueItem(track_id="t9", media_file_id=9, title="T9", artist="A",
                                         source={"kind": "file", "path": "/music/9.flac", "format": "FLAC"},
                                         duration_seconds=LENGTH)], position="next") == 1
        monkeypatch.setattr(engine_mod, "_probe", read)
        return read(src)
    monkeypatch.setattr(engine_mod, "_probe", slowly)
    rig.e.post("select", item=rig.mgr.queue.item_at(3))
    rig.tick()
    rig.tick(4, plays=0.25)
    assert refused == [3, 1] and rig.at() == ("playing", 2, 1.0) and rig.st["song"] == "T3"
    assert [it.track_id for it in rig.mgr.queue.snapshot()] == ["t1", "t3", "t9", "t4"]
    assert rig.mgr.remove(1)                    # the one it left is no more the one that plays


def test_the_track_whose_stream_the_card_waits_for_stays_in_the_queue(rig):
    rig.mgr.queue.item_at(3).play = {"kind": "pending"}
    rig.e.post("select", item=rig.mgr.queue.item_at(3))
    rig.tick()
    assert rig.at()[:2] == ("loading", 3)
    _stays(rig, 3)


@pytest.mark.parametrize("by", ["a Stop", "a track that did not open"])
def test_the_slot_a_stopped_card_stood_on_is_removed(rig, monkeypatch, by):
    """Nothing plays: the page shows what took its place, and Play starts it."""
    if by == "a Stop":
        rig.play(slot=2, seconds=3)
        rig.e.post("stop")
        rig.tick()
    else:
        rig.audio.busy = True
        rig.play(slot=2, seconds=0)
        rig.audio.busy = False
    assert rig.at() == ("stopped", 2, 0.0)
    assert rig.mgr.remove(2)
    rig.tick()
    assert rig.at() == ("stopped", 2, 0.0) and rig.st["song"] == "T3"
    rig.e.post("play")
    rig.tick()
    assert (rig.st["state"], rig.st["track_index"], rig.st["song"]) == ("playing", 2, "T3")


def _held(rig):
    rig.play(slot=2, at=60.0, seconds=3)
    rig.audio.unplug(DAC)
    rig.tick()


def test_the_spot_moves_with_a_seek_and_follows_its_track(rig):
    _held(rig)
    rig.e.post("seek", seconds=100.0)
    rig.tick()
    _gone(rig, 2, 100.0)
    rig.mgr.queue.remove(1)
    rig.e.post("resync")
    rig.tick()
    _gone(rig, 1, 100.0)
    assert rig.opened == [DAC]


@pytest.mark.parametrize("word", ["removed", "stop"])
def test_the_spot_goes_with_its_track_or_a_stop(rig, word):
    _held(rig)
    if word == "removed":
        rig.mgr.queue.remove(2)
    rig.e.post("resync" if word == "removed" else "stop")
    rig.tick()
    assert rig.at() == ("stopped", 2, 0.0)
    assert "resume" not in rig.st and "output_event" not in rig.st


def test_the_last_track_removed_while_its_spot_is_held_leaves_play_a_slot(rig):
    rig.play(slot=4, at=60.0, seconds=3)
    rig.audio.unplug(DAC)
    rig.tick()
    _gone(rig, 4, 63.0)
    rig.mgr.queue.remove(4)
    rig.e.post("resync")
    rig.tick()
    rig.audio.plug(DAC)
    rig.e.post("play")
    rig.tick()
    rig.tick(4, plays=0.25)
    assert rig.at() == ("playing", 3, 1.0)


def _switched(rig):
    """Another output's spot, taken over as it stood paused."""
    rig.b.resume_at(3, 30.0)
    rig.tick()


def _waits(rig):
    """A start on a slot whose stream is on its way."""
    rig.items[2].play = {"kind": "pending"}
    rig.e.post("select", item=rig.mgr.queue.item_at(3), seconds=30.0)
    rig.tick()


def _wait_paused(rig):
    _waits(rig)
    rig.e.post("pause")
    rig.tick()


def _paused(rig):
    rig.play(slot=3, at=30.0, seconds=0)
    rig.e.post("pause")
    rig.tick()


def _card_went(rig):
    rig.play(slot=3, at=30.0, seconds=0)
    rig.audio.unplug(DAC)
    rig.tick()
    rig.audio.plug(DAC)


HELD = pytest.mark.parametrize("hold", [_switched, _waits, _wait_paused, _paused, _card_went],
                               ids=lambda f: f.__name__.strip("_"))


def _on(rig):
    """The slot the output says, its track and the second."""
    state, slot, at = rig.at()
    item = rig.mgr.queue.item_at(slot)
    return state, slot, item and item.title, at


def _play(rig):
    for it in rig.items:
        it.play = None              # every stream has landed by now
    rig.e.post("play")
    rig.tick()
    return _on(rig)


@HELD
@pytest.mark.parametrize("heard", [True, False], ids=["the loop looked", "play came first"])
def test_a_spot_follows_its_track_however_it_came_to_be_held(rig, hold, heard):
    """Only a lost card's did, and a start's that waited: after a switch, or a
    Pause of the wait, a row swiped away above it made Play start the next
    track at this one's second."""
    hold(rig)
    held = rig.st["state"]
    assert _on(rig) == (held, 3, "T3", 30.0)
    rig.mgr.queue.remove(1)
    if heard:
        rig.e.post("resync")
        rig.tick()
        assert _on(rig) == (held, 2, "T3", 30.0) and rig.st["length"] == LENGTH
    assert _play(rig) == ("playing", 2, "T3", 30.0)


@HELD
@pytest.mark.parametrize("edits", [(3,), (3, 1), (1, 2)], ids=["it", "it, then one above", "one above, then it"])
@pytest.mark.parametrize("together", [True, False])
def test_a_spot_goes_with_its_track_and_play_starts_what_took_its_place(rig, hold, edits, together):
    hold(rig)
    for slot in edits:
        rig.mgr.queue.remove(slot)
        if not together:
            rig.e.post("resync")
            rig.tick()
    if together:
        rig.e.post("resync")
        rig.tick()
    slot = 4 - len(edits)
    assert _on(rig) == ("stopped", slot, "T4", 0.0) and "resume" not in rig.st
    rig.tick(4)
    assert _on(rig) == ("stopped", slot, "T4", 0.0)        # and sounds at his Play alone
    assert _play(rig) == ("playing", slot, "T4", 0.0)


# What moves the third track, or takes it, before the loop has heard of it
EDITS = pytest.mark.parametrize("slot, stands", [(1, (2, "T3", 0.0)), (3, (3, "T4", 0.0))], ids=["moved", "removed"])


@EDITS
@pytest.mark.parametrize("paused", [False, True])
def test_a_seek_before_an_edit_is_heard_of_is_of_the_track_that_sounds(rig, slot, stands, paused):
    """The queue committed an edit, and the Seek came before its word: the
    number was another track's by then, and that one played from the second."""
    rig.play(slot=3, at=28.0, seconds=2)
    if paused:
        rig.e.post("pause")
        rig.tick()
    rig.mgr.queue.remove(slot)
    rig.e.post("seek", seconds=90.0)
    rig.e.post("resync")
    rig.tick()
    at, title, second = stands
    assert _on(rig) == ("paused" if paused else "playing", at, title, 90.0 if title == "T3" else second)


@EDITS
def test_a_card_that_went_while_paused_opens_the_track_that_was_on_it(rig, slot, stands):
    rig.play(slot=3, at=28.0, seconds=2)
    rig.e.post("pause")
    rig.tick()
    rig.e.post("play")
    rig.audio.unplug(DAC)
    rig.audio.plug(DAC)
    start = rig.e._start_stream

    def edited_meanwhile():
        rig.mgr.queue.remove(slot)
        start()
    rig.e._start_stream = edited_meanwhile
    rig.e._handle(rig.e._commands.get())
    rig.e._start_stream = start
    rig.e.post("resync")
    rig.tick()
    at, title, second = stands
    assert _on(rig) == ("playing", at, title, 30.0 if title == "T3" else second)


@pytest.mark.parametrize("slot, stands", [(1, (2, "T3")), (2, (2, "T3")), (3, (3, "T4"))],
                         ids=["one before both", "the one that ends", "the next"])
def test_the_next_track_at_another_rate_is_started_where_it_sits_by_then(rig, slot, stands):
    rig.lengths["/music/2.flac"] = 2
    rig.rates["/music/3.flac"] = 2 * RATE
    rig.play(slot=2, seconds=1)
    assert _on(rig) == ("playing", 2, "T2", 1.0) and rig.e._pending_switch == 3
    rig.stream.ask(1.0)
    rig.mgr.queue.remove(slot)
    rig.e._advance()
    rig.e.post("resync")
    rig.tick()
    assert _on(rig) == ("playing", *stands, 0.0)


@pytest.mark.parametrize("order", ["the edit first", "the stream first"])
def test_a_stream_that_lands_as_the_queue_is_edited_starts_its_track(rig, order):
    """The word named the slot, and the slot was another's as the loop came to
    it: the start waited on for a stream that had landed."""
    _waits(rig)
    rig.items[2].play = None
    if order == "the edit first":
        rig.mgr.queue.remove(1)
        rig.mgr._slot_ready(rig.items[2])
    else:
        rig.mgr._slot_ready(rig.items[2])
        rig.mgr.queue.remove(1)
    rig.e.post("resync")
    rig.tick()
    assert _on(rig) == ("playing", 2, "T3", 30.0)


def test_a_tapped_track_is_the_one_that_plays_however_long_the_loop_was_busy(rig):
    """Opening a file takes the loop seconds (a disk that wakes): a tap waits
    for it, and so does the word of an edit made after the tap."""
    rig.play(slot=1)
    assert rig.b.select(3)
    rig.mgr.queue.remove(2)
    rig.b.queue_changed("remove")
    rig.tick()
    assert _on(rig) == ("playing", 2, "T3", 0.0)
    assert rig.b.select(3)
    rig.mgr.queue.remove(3)
    rig.b.queue_changed("remove")
    rig.tick(4, plays=0.25)
    assert _on(rig) == ("playing", 2, "T3", 1.0)           # it was taken out of the queue: what plays plays on


def _pressed(rig, kind, **kw):
    rig.play(slot=3, seconds=1)
    return lambda: rig.e.post(kind, **kw)


def _tapped(rig):
    rig.play(slot=2, seconds=1)
    return lambda: rig.b.select(3)


def _ends_before_another_rate(rig):
    rig.lengths["/music/2.flac"] = 2
    rig.rates["/music/3.flac"] = 2 * RATE
    rig.play(slot=2, seconds=1)
    return lambda: rig.stream.ask(1.0)


def _ends_as_one_is_queued(rig):
    _tail(rig)
    for _ in range(5):
        rig.stream.ask(0.25)
    rig.mgr.queue.append([_item(5)])
    return lambda: rig.e._handle(engine_mod.Command("resync"))      # ahead of the ended stream's word


def _removed_as_it_plays(rig):
    rig.play(slot=3, seconds=1)
    rig.mgr.queue.remove(3)
    return lambda: rig.e.post("resync")


@pytest.mark.parametrize("begins, stands", [
    (_tapped, (2, "T3", 0.0)), (lambda rig: _pressed(rig, "seek", seconds=90.0), (2, "T3", 90.0)),
    (_ends_before_another_rate, (2, "T3", 0.0)), (_ends_as_one_is_queued, (4, "T5", 0.0)),
    (_removed_as_it_plays, (2, "T4", 0.0))],
    ids=["a tap", "a seek", "at another rate", "queued as the stream ended", "in a removed one's place"])
def test_an_edit_between_a_starts_look_and_its_opening_leaves_it_its_track(rig, begins, stands):
    """The start had found its slot; a row above it went before it read what
    stands there."""
    go = begins(rig)
    down = rig.e._teardown_pipeline

    def taken_down():
        rig.e._teardown_pipeline = down
        rig.mgr.queue.remove(1)
        down()
    rig.e._teardown_pipeline = taken_down
    go()
    rig.tick()
    assert _on(rig) == ("playing", *stands)
    rig.e.post("resync")
    rig.tick()
    assert _on(rig) == ("playing", *stands)


def test_no_edit_lands_while_the_loop_reads_what_starts_at_another_rate(rig, monkeypatch):
    """Two reads, the slot by its number and the queue it is a number of."""
    go, read = _ends_before_another_rate(rig), rig.e._renumber

    def edited_behind_it():
        read()

        def edit():
            if rig.mgr.queue.reading().acquire(blocking=False):
                rig.mgr.queue.remove(1)
                rig.mgr.queue.reading().release()
        other = threading.Thread(target=edit)
        other.start()
        other.join()
    monkeypatch.setattr(rig.e, "_renumber", edited_behind_it)
    go()
    rig.tick()
    assert _on(rig) == ("playing", 3, "T3", 0.0)


def test_a_stream_that_lands_elsewhere_leaves_a_start_waiting_as_it_was(rig, monkeypatch):
    """The start walked past a track to come to the wait, and says so while it
    waits: made again at every landing, it said so no more."""
    told = _told(rig, monkeypatch, 2)
    for it in rig.items[2:]:
        it.play = {"kind": "pending"}
    rig.play(slot=2, seconds=0)
    assert _on(rig)[:3] == ("loading", 3, "T3") and list(told.values()) == ["“T2” doesn't play here — skipped"]
    said, stands = len(rig.said), rig.st["skipped"]
    rig.items[3].play = None
    rig.mgr._slot_ready(rig.items[3])
    rig.tick(2)
    assert len(rig.said) == said and rig.st["skipped"] == stands


def test_a_second_said_before_an_edit_is_heard_of_is_of_the_track_that_sounds(rig, settle):
    """The status is said each second, and named the slot: one said between an
    edit and its word was of the next track, and the listen was cut in two."""
    rig.play(slot=3, seconds=4)
    rig.mgr.queue.remove(1)
    rig.e._emit_status()
    assert _on(rig) == ("playing", 2, "T3", 4.0)
    rig.e.post("resync")
    rig.tick(8, plays=0.25)
    assert settle() == []


def test_a_slot_said_before_an_edit_is_heard_of_is_said_again_after_the_next(rig):
    """A row put in above and one removed, a Pause between the two: the number
    was the first one's again at the edits' words, and the page kept the one
    said with the Pause."""
    rig.play(slot=3, seconds=1)
    rig.mgr.queue.insert_after(0, [_item(5)])
    rig.e.post("pause")
    rig.tick()
    assert _on(rig) == ("paused", 4, "T3", 1.0)
    rig.mgr.queue.remove(1)
    for _ in range(2):
        rig.e.post("resync")
    rig.tick()
    assert _on(rig) == ("paused", 3, "T3", 1.0)


@HELD
def test_a_spot_goes_with_the_queue_it_was_in(rig, hold):
    """A new queue put together without playing is started at its head."""
    hold(rig)
    fresh = [QueueItem(track_id=f"n{n}", media_file_id=10 + n, title=f"N{n}", duration_seconds=LENGTH,
                       source={"kind": "file", "path": f"/music/n{n}.flac", "format": "FLAC"}) for n in range(1, 5)]
    rig.mgr.queue.replace(fresh)
    rig.b.queue_changed("replace")
    rig.tick()
    assert _on(rig) == ("stopped", 1, "N1", 0.0)
    assert _play(rig) == ("playing", 1, "N1", 0.0)


@pytest.mark.parametrize("opens", [True, False])
@pytest.mark.parametrize("edit, follows", [("two removed", "T4"), ("a new queue", "N1")])
def test_the_queue_edited_while_a_file_is_opened_is_followed_from_there(rig, monkeypatch, edit, follows, opens):
    """A disk that wakes, a stream far away: up to ten seconds, and the queue
    its slot was read in is another by then. The track that opens and the one
    walked past alike."""
    def probe(src):
        if src == "/music/3.flac":
            if edit == "two removed":
                for slot in (3, 1):
                    rig.mgr.queue.remove(slot)
                    rig.b.queue_changed("remove")
            else:
                rig.mgr.queue.replace([_item(n, "N") for n in range(1, 5)])
                rig.b.queue_changed("replace")
            return (RATE, 2, LENGTH) if opens else None
        return RATE, 2, LENGTH
    monkeypatch.setattr(engine_mod, "_probe", probe)
    rig.mgr.queue.append([_item(n) for n in (5, 6)])
    rig.e.post("select", item=rig.mgr.queue.item_at(3))
    rig.tick(2)
    slot = 2 if edit == "two removed" else 1
    assert _on(rig)[1:3] == (slot, follows)


def test_a_track_stopped_at_and_removed_leaves_play_what_took_its_place(rig):
    rig.play(slot=4)
    rig.e.post("stop")
    rig.mgr.queue.remove(4)
    rig.e.post("resync")
    rig.tick()
    assert _on(rig) == ("stopped", 3, "T3", 0.0)
    assert _play(rig) == ("playing", 3, "T3", 0.0)


# -- a track walked past ----------------------------------------------------------------------

@pytest.mark.parametrize("bad, words", [((2,), "“T2” doesn't play here — skipped"),
                                        ((2, 3, 4), "3 tracks don't play here — skipped")])
def test_a_skip_is_said_once_to_the_pages_that_were_there(rig, monkeypatch, bad, words):
    """Its words stand on the status with what it led to, the next track
    playing well: a page told them again after every lost link, and one opened
    during that track told them too."""
    from playback.base import new_id
    from tests.test_output_events_js import NODE, _run
    if NODE is None:
        pytest.skip("node not installed")
    monkeypatch.setattr(engine_mod, "_probe", lambda src: None if int(src.rsplit("/", 1)[1][:-5]) in bad
                        else (RATE, 2, LENGTH))
    rig.play(slot=1, seconds=1)
    opens = lambda: {**rig.st, "event_floor": new_id()}
    first = opens()
    rig.e.post("select", item=rig.mgr.queue.item_at(2))
    rig.tick()
    said = dict(rig.st)
    rig.tick(4, plays=0.25 if said["state"] == "playing" else 0)
    later = dict(rig.st)
    lost, gone_by = {"state": "disconnected"}, {"pass": 60_000}
    out = _run({"there": [first, said, later, gone_by, lost, opens(), later, gone_by, lost, opens()],
                "opened later": [opens(), later]})
    told = [[html.unescape(t["text"]) for t in step["shown"]] for step in out["there"]]
    assert told[:4] == [[], [words], [words], []]
    assert told[4:] == [[]] * 6
    assert [step["shown"] for step in out["opened later"]] == [[], []]


def _item(n, name="T"):
    return QueueItem(track_id=f"{name.lower()}{n}", media_file_id=n, title=f"{name}{n}", duration_seconds=LENGTH,
                     source={"kind": "file", "path": f"/music/{n if name == 'T' else name + str(n)}.flac", "format": "FLAC"})


def _told(rig, monkeypatch, *bad):
    """The skips the statuses name, each once; the tracks of those numbers do
    not open."""
    monkeypatch.setattr(engine_mod, "_probe", lambda src: None if int(src.rsplit("/", 1)[1][:-5]) in bad
                        else (RATE, 2, LENGTH))
    told = {}
    rig.mgr.subscribe_status(lambda st, _item: st.get("skipped") and told.update({st["skipped"]["id"]: st["skipped"]["text"]}))
    return told


def test_a_skip_is_said_once_however_the_queue_is_edited_behind_it(rig, monkeypatch):
    """Each edit looks at what follows again, and past the same track: it was
    told of at every row removed."""
    told = _told(rig, monkeypatch, 2, 5)
    rig.lengths["/music/1.flac"] = 6.0
    rig.play(slot=1, seconds=1)
    assert list(told.values()) == ["“T2” doesn't play here — skipped"]
    for _ in range(2):
        rig.mgr.queue.remove(3)
        rig.b.queue_changed("remove")
        rig.tick(2, plays=0.25)
    assert rig.at()[:2] == ("playing", 1) and len(told) == 1
    rig.mgr.queue.append([_item(5)])
    rig.b.queue_changed("append")
    rig.tick(2, plays=0.25)
    assert list(told.values())[1:] == ["2 tracks don't play here — skipped"]


def test_a_skip_found_while_paused_is_said_at_the_play(rig, monkeypatch):
    told = _told(rig, monkeypatch, 5)
    rig.lengths["/music/4.flac"] = 2.0
    rig.play(slot=4, seconds=1)
    rig.e.post("pause")
    rig.tick()
    rig.mgr.queue.append([_item(5), _item(6)])
    rig.b.queue_changed("append")
    rig.tick(2)
    rig.e.post("play")
    rig.tick(8, plays=0.25)
    assert _on(rig)[:3] == ("playing", 6, "T6")
    assert list(told.values()) == ["“T5” doesn't play here — skipped"]


def test_a_queue_at_rest_takes_a_new_order(rig, monkeypatch):
    """The sheet's drag after a start of the node: no slot plays, and the row
    went back with no word."""
    from routers import player
    monkeypatch.setattr(player, "manager", rig.mgr)
    rig.e._emit_status()
    assert rig.at()[:2] == ("stopped", 0)
    order = ["t2", "t1", "t3", "t4"]
    assert player.reorder(player.ReorderRequest(order=order))["ok"]
    assert [it.track_id for it in rig.mgr.queue.snapshot()] == order
    rig.b.play()
    rig.tick()
    assert _on(rig)[:3] == ("playing", 1, "T2")


# -- the listen ------------------------------------------------------------------------------

def test_a_lost_card_and_the_play_after_it_are_one_listen(rig, settle):
    rig.play(slot=2, seconds=5)
    rig.audio.unplug(DAC)
    rig.tick(8)
    assert settle() == []
    rig.audio.plug(DAC)
    rig.b.play()
    rig.tick()
    rig.tick(12, plays=0.25)
    assert settle() == []
    rig.e.post("select", item=rig.mgr.queue.item_at(3))
    rig.tick()
    rig.tick(4, plays=0.25)
    assert settle() == [("t2", 8)]


def test_another_track_after_a_lost_card_ends_the_listen_where_it_was(rig, settle):
    rig.play(slot=2, seconds=5)
    rig.audio.unplug(DAC)
    rig.tick()
    rig.audio.plug(DAC)
    rig.play(slot=3, seconds=1)
    assert settle() == [("t2", 5)]


def test_a_card_lost_under_the_last_track_closes_no_session(rig, monkeypatch):
    from playback import sessions
    closed = []
    monkeypatch.setattr(sessions, "close_active_session", lambda *a: closed.append(a))
    rig.play(slot=4, seconds=3)
    rig.audio.unplug(DAC)
    rig.tick()
    assert not closed


# -- letting go ------------------------------------------------------------------------------

def test_a_stream_that_does_not_close_is_kept_for_the_calls_that_may_still_come(rig, monkeypatch):
    """Core Audio leaves the unit of a dead device open: the callbacks it holds
    are freed with the stream's object."""
    monkeypatch.setattr(engine_mod, "_unclosed", [])
    rig.play()
    rig.audio.refuses_close = True
    dead = rig.stream
    rig.audio.unplug(DAC)
    rig.tick()
    assert engine_mod._unclosed == [dead] and devices._open_streams == 0
    dead.ask(0.25)
    rig.audio.refuses_close = False
    rig.audio.plug(DAC)
    rig.b.play()
    rig.tick()
    rig.tick(4, plays=0.25)
    assert rig.st["state"] == "playing"


def test_a_look_for_devices_leaves_an_open_stream_alone(rig):
    rig.play()
    looks = rig.audio.looks
    devices.rescan()
    assert rig.audio.looks == looks


# -- the gate -----------------------------------------------------------------------------------

@pytest.mark.parametrize("attached", [True, False])
def test_a_play_with_the_card_away_is_told_at_once(rig, monkeypatch, attached):
    import routers.settings as settings_router
    monkeypatch.setattr(settings_router, "_read",
                        {"output.type": "local", "output.local_device": DAC_ID}.get)
    rig.audio.unplug(DAC)
    devices.device_lost()
    if not attached:
        rig.mgr._active = None
    with pytest.raises(OutputDown) as e:
        rig.mgr.ensure_active()
    assert str(e.value) == f"'{DAC}' is offline — turn it on, or pick another output in Settings → Audio output"


# -- the loop itself -----------------------------------------------------------------------------

class RealTimeCard(Stream):
    """A card that asks on a thread of its own until it goes."""

    def start(self):
        super().start()
        threading.Thread(target=self._asks, daemon=True).start()

    def _asks(self):
        while self.running and self.card in self.audio.hardware:
            self.ask(0.05)
            time.sleep(0.05)


@pytest.mark.parametrize("says", [True, False])
def test_the_running_engine_stops_when_its_card_goes(monkeypatch, tmp_path, says):
    if engine_mod.shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg not installed")
    track = tmp_path / "a.flac"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=440:r=8000:d=60", "-ac", "2", str(track)],
                   check=True)
    audio = Audio(SPEAKERS, DAC)
    audio.says = says
    monkeypatch.setattr(sys.modules[__name__], "RATE", 8000)
    monkeypatch.setattr(sys.modules[__name__], "Stream", RealTimeCard)
    monkeypatch.setattr(engine_mod, "sd", audio)
    monkeypatch.setattr(devices, "sd", audio)
    monkeypatch.setattr(devices, "_reinit_survives_elsewhere", lambda: True)
    monkeypatch.setattr(devices, "_open_streams", 0)
    monkeypatch.setattr(devices, "_stale", False)
    monkeypatch.setattr(engine_mod, "_STILL_LIMIT", 1.0)
    from playback.queue import CanonicalQueue
    queue, said, stopped = CanonicalQueue(), [], threading.Event()
    queue.replace([QueueItem(track_id="t", media_file_id=1, title="t", duration_seconds=60.0,
                             source={"kind": "file", "path": str(track), "format": "FLAC"})])
    monkeypatch.setattr(engine_mod.settings.__class__, "translate_to_local_path", lambda self, p: p)

    def status(s):
        said.append(s)
        if s.state == "playing" and s.position > 1.0 and audio.hardware[-1].name == DAC:
            audio.unplug(DAC)
        elif s.state == "stopped" and s.extra:
            stopped.set()
    engine = engine_mod.Engine(queue, status, DAC_ID, False)
    engine.start()
    try:
        engine.post("play")
        assert stopped.wait(20)
    finally:
        engine.shutdown()
    last = said[-1]
    assert last.state == "stopped" and 1.0 < last.position < 4.0
    assert last.extra["resume"]["position"] == last.position and last.extra["output_event"]["kind"] == "gone"
