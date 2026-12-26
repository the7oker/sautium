"""What the built-in output opens (playback/local/engine.py): a rip here or
the proxy's stream, nothing else a slot may name — as the DLNA and browser
outputs — and ffprobe takes its input as an input."""

import io
import subprocess
import sys
import threading
import types
from pathlib import Path

import numpy as np
import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from config import settings  # noqa: E402
from playback.local import engine as engine_mod  # noqa: E402
from playback.local.backend import LocalBackend  # noqa: E402
from playback.queue import CanonicalQueue, QueueItem  # noqa: E402


def _slot(source: dict) -> QueueItem:
    return QueueItem(track_id="t", media_file_id=None, source=source, title="t")


def test_the_built_in_output_opens_a_rip_or_a_stream_and_nothing_else(monkeypatch):
    from streaming import service as streaming_service

    class Proxy:
        def url_for(self, token):
            return f"http://127.0.0.1:8832/preview/{token}"
    monkeypatch.setattr(streaming_service, "get_proxy", lambda: Proxy())
    engine = engine_mod.Engine(CanonicalQueue(), lambda _s: None, None, False)
    assert engine._source_url(_slot({"kind": "file", "path": "/music/a.flac"})) \
        == settings.translate_to_local_path("/music/a.flac")
    assert engine._source_url(_slot({"kind": "proxy", "token": "tok"})).endswith("/preview/tok")
    for source in ({"kind": "uri", "uri": "file:///elsewhere/a.flac"},
                   {"kind": "uri", "uri": "http://192.0.2.4/a.flac"},
                   {"kind": "uri", "uri": "/elsewhere/a.flac"},
                   {"kind": "hqp", "path": "/box/a.flac", "format": "FLAC"},
                   {"kind": "track"}, {"kind": "unplayable", "reason": "x"}):
        assert engine._source_url(_slot(source)) is None, source


def test_ffprobe_takes_the_source_as_its_input(monkeypatch):
    seen = []

    def run(cmd, **_kw):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="44100,2\n180.5\n", stderr="")
    monkeypatch.setattr(engine_mod.subprocess, "run", run)
    assert engine_mod._probe("-a-name.flac") == (44100, 2, 180.5)
    assert seen[0][-2:] == ["-i", "-a-name.flac"]


def test_a_track_that_ends_before_the_next_ones_stream_has_landed_waits_for_it(monkeypatch):
    """The slot was walked past as unplayable while its stream was on its way,
    and three of them ended the album (B-557)."""
    queue = CanonicalQueue()
    slots = [_slot({"kind": "file", "path": f"/music/{n}.flac"}) for n in (1, 2, 3)]
    slots[1].play = {"kind": "pending"}
    queue.replace(slots)
    said, opened = [], []
    engine = engine_mod.Engine(queue, said.append, None, False)
    monkeypatch.setattr(engine_mod, "_probe", lambda src: (44100, 2, 100.0))
    monkeypatch.setattr(engine, "_spawn_ffmpeg", lambda src, *a, **k: opened.append(src))
    monkeypatch.setattr(engine, "_open_stream", lambda rate, channels: True)
    monkeypatch.setattr(engine, "_prefill_and_start", lambda: True)
    engine._stream_rate, engine._stream_channels = 44100, 2
    engine._ring = types.SimpleNamespace(available_read=lambda: left[0], frames_read=99, closed=False)
    engine._index, engine._current, engine._state = 1, slots[0], "playing"
    engine._boundaries = [(1, 0, 100.0, slots[0])]
    engine._ffmpeg = types.SimpleNamespace(poll=lambda: 0, kill=lambda: None)      # its decode is over
    left = [512]
    engine._advance()
    engine._advance()
    assert not said and not opened                  # what is in the ring plays out
    left[0] = 0
    engine._advance()
    assert (said[-1].state, said[-1].queue_index) == ("loading", 2) and not opened
    slots[1].play = {"kind": "file", "path": "/music/2.flac"}
    engine._handle(engine_mod.Command("slot_ready", item=slots[1]))
    assert opened == [settings.translate_to_local_path("/music/2.flac")]
    assert (said[-1].state, said[-1].queue_index) == ("playing", 2)


_WORD = {1: "“t” doesn't play here — skipped", 2: "2 tracks don't play here — skipped",
         4: "4 tracks don't play here — skipped", 5: "too many unplayable tracks", 6: "too many unplayable tracks"}


def _skip(status) -> str:
    assert "error" not in status.extra
    return (status.extra.get("skipped") or {}).get("text")


def _engine(monkeypatch, opens: list):
    """An engine over a queue of slots, each opening or not (`opens`), with no
    device and no decoder: what it says, and the slots it decodes."""
    queue, said, opened = CanonicalQueue(), [], []
    queue.replace([_slot({"kind": "file", "path": f"/music/{n}.flac"}) for n in range(1, len(opens) + 1)])
    good = {settings.translate_to_local_path(f"/music/{n}.flac") for n, ok in enumerate(opens, 1) if ok}
    engine = engine_mod.Engine(queue, said.append, None, False)
    monkeypatch.setattr(engine_mod, "_probe", lambda src: (44100, 2, 100.0) if src in good else None)
    monkeypatch.setattr(engine, "_open_stream", lambda rate, channels: True)
    monkeypatch.setattr(engine, "_prefill_and_start", lambda: True)
    monkeypatch.setattr(engine, "_spawn_ffmpeg",
                        lambda src, *a, **k: opened.append(int(Path(src).stem)))
    engine._stream_rate, engine._stream_channels = 44100, 2
    return engine, queue, said, opened


@pytest.mark.parametrize("bad", [1, 4, 5])
def test_a_queue_that_opens_nowhere_says_so(monkeypatch, bad):
    """Fewer than five files that do not open ended in a plain stop (B-599)."""
    engine, _queue, said, opened = _engine(monkeypatch, [False] * bad)
    engine._handle(engine_mod.Command("select", item=_queue.item_at(1)))
    assert (said[-1].state, _skip(said[-1])) == ("stopped", _WORD[bad])
    assert not opened


def test_tracks_walked_past_on_the_way_to_one_that_opens_are_said(monkeypatch):
    engine, _queue, said, opened = _engine(monkeypatch, [False, False, True])
    engine._handle(engine_mod.Command("select", item=_queue.item_at(1)))
    assert (said[-1].state, said[-1].queue_index, _skip(said[-1])) == ("playing", 3, _WORD[2])
    assert opened == [3]


@pytest.mark.parametrize("bad", [0, 2, 6])
def test_a_tail_that_does_not_open_says_so_as_the_last_track_ends(monkeypatch, bad):
    engine, queue, said, opened = _engine(monkeypatch, [True] + [False] * bad)
    ring = types.SimpleNamespace(available_read=lambda: 0, frames_read=99, closed=False)
    engine._ring = ring
    engine._index, engine._current, engine._state = 1, queue.item_at(1), "playing"
    engine._boundaries = [(1, 0, 100.0, queue.item_at(1))]
    engine._ffmpeg = types.SimpleNamespace(poll=lambda: 0, kill=lambda: None)
    engine._advance()
    assert (said[-1].state, _skip(said[-1])) == \
        ("stopped", _WORD.get(bad))


def test_a_track_queued_behind_a_tail_that_does_not_open_is_reached(monkeypatch):
    """The tail walked again counted twice: a radio fill behind three such
    files was the sixth in a row, never tried."""
    engine, queue, said, opened = _engine(monkeypatch, [True, False, False, False, True])
    late = queue.item_at(5)
    queue.remove(5)
    engine._ring = types.SimpleNamespace(available_read=lambda: 512, frames_read=99, closed=False,
                                         reopen=lambda: True)
    engine._index, engine._current, engine._state = 1, queue.item_at(1), "playing"
    engine._boundaries = [(1, 0, 100.0, queue.item_at(1))]
    engine._ffmpeg = types.SimpleNamespace(poll=lambda: 0, kill=lambda: None)
    engine._advance()
    assert engine._ring.closed
    queue.append([late])
    engine._handle(engine_mod.Command("resync"))
    assert opened == [5]


# -- the queue edited while the next track is in the ring already (B-633 b) ------------

RATE = 1000


class Deck:
    """The engine's loop turned by hand over its real ring: a track is two
    seconds of its own number (a `silent` one opens and gives none), decoded
    at once, its decoder over when `ends` says so; the card reads as much as
    the test asks."""

    def __init__(self, monkeypatch, rates: dict = {}, tracks: int = 5, bad: tuple = (), silent: tuple = ()):
        self.e, self.queue, self.said, self.opened = _engine(monkeypatch, [True] * tracks)
        self.slots, self.silent = self.queue.snapshot(), silent
        monkeypatch.setattr(engine_mod, "_probe", lambda src: None if int(Path(src).stem) in bad else
                            (rates.get(int(Path(src).stem), RATE), 2, 2.0))
        monkeypatch.setattr(self.e, "_open_stream", self._open)
        monkeypatch.setattr(self.e, "_spawn_ffmpeg", self._decode)
        self.e._handle(engine_mod.Command("select", item=self.slots[1]))
        self.hears(1000)
        self.ends()

    def _open(self, rate, channels):
        self.e._ring = engine_mod._Ring(16 * RATE, channels)
        self.e._stream_rate, self.e._stream_channels, self.e._written_frames = rate, channels, 0
        return True

    def _decode(self, src, rate, channels, seek_to, **_kw):
        n = int(Path(src).stem)
        self.opened.append(n)
        self.e._ffmpeg = types.SimpleNamespace(poll=lambda: None, kill=lambda: None)
        self.e._pump_stop.clear()
        frames = 0 if n in self.silent else max(0, 2000 - int(1000 * seek_to))
        pcm = np.full((frames, channels), n, dtype=np.int32).tobytes()
        self.e._pump_loop(types.SimpleNamespace(stdout=io.BytesIO(pcm)), self.e._ring, channels, self.e._pump_stop)

    def ends(self):
        self.e._ffmpeg = types.SimpleNamespace(poll=lambda: 0, kill=lambda: None)
        self.e._advance()

    def hears(self, frames: int) -> list:
        """The tracks the card reads in that many frames."""
        out = np.zeros((frames, 2), dtype=np.int32)
        got = self.e._ring.read_into(out)
        return [int(n) for n in dict.fromkeys(out[:got, 0])]

    def edited(self, edit):
        edit(self.queue)
        self.e._handle(engine_mod.Command("resync"))

    @property
    def at(self):
        return self.said[-1].state, self.said[-1].queue_index, round(self.said[-1].position, 1)


def _new(n: int) -> QueueItem:
    return _slot({"kind": "file", "path": f"/music/{n}.flac"})


@pytest.mark.parametrize("paused", [False, True])
@pytest.mark.parametrize("edit, plays, slot", [
    (lambda q: q.remove(3), [4, 5], 3),
    (lambda q: q.remove(1), [3, 4], 2),
    (lambda q: q.insert_after(2, [_new(1)]), [1, 3], 3),
    (lambda q: q.reorder([q.item_at(n) for n in (1, 2, 5, 3, 4)]), [5, 3], 3),
], ids=["the next goes", "one before goes", "play next", "a new order"])
def test_an_edit_near_a_tracks_end_decides_what_plays_next(monkeypatch, edit, plays, slot, paused):
    """The track decoded ahead kept the number it had: it played whatever the
    queue said by then, named by another's slot, and the one that followed it
    there was passed over."""
    deck = Deck(monkeypatch)
    assert deck.opened == [2, 3]
    if paused:
        deck.e._state = "paused"
    deck.edited(edit)
    deck.e._state = "playing"
    assert deck.hears(1500) == [2, plays[0]]
    deck.e._advance()
    assert deck.at == ("playing", slot, 0.5)
    deck.ends()
    assert deck.hears(3000)[-1] == plays[1]
    deck.e._advance()
    assert deck.at[:2] == ("playing", slot + 1)


@pytest.mark.parametrize("rates", [{}, {5: 2 * RATE}], ids=["in the ring", "waits for it to drain"])
@pytest.mark.parametrize("paused", [False, True])
def test_a_track_added_as_the_last_one_ends_plays_after_it(monkeypatch, paused, rates):
    """Its end was in the ring already. Added while it was paused there, the
    track was not looked at: Play heard the last seconds out and stopped."""
    deck = Deck(monkeypatch, tracks=4, rates=rates)
    deck.ends()
    deck.ends()
    assert deck.opened == [2, 3, 4] and deck.e._ring.closed
    deck.hears(4500)
    deck.e._advance()
    assert deck.at == ("playing", 4, 1.5)
    monkeypatch.setattr(deck.e, "_stream", types.SimpleNamespace(start=lambda: None, stop=lambda: None))
    if paused:
        deck.e._handle(engine_mod.Command("pause"))
    deck.edited(lambda q: q.append([_new(5)]))
    assert deck.at == ("paused" if paused else "playing", 4, 1.5)
    deck.e._handle(engine_mod.Command("play"))
    assert deck.hears(500) == [4]
    deck.e._advance()
    deck.e._advance()
    assert deck.opened == [2, 3, 4, 5] and deck.at == ("playing", 5, 0.0)


def test_a_track_added_after_a_pause_at_the_last_ones_very_end_waits_for_play(monkeypatch):
    """The card was told the stream is over: nothing sounds, and Play is the
    person's."""
    deck = Deck(monkeypatch, tracks=3)
    deck.ends()
    deck.hears(3000)
    assert deck.e._ring.end()
    deck.e._state = "paused"
    deck.edited(lambda q: q.append([_new(4)]))
    deck.e._advance()
    assert deck.at[0] == "stopped" and deck.opened == [2, 3]


@pytest.mark.parametrize("rates", [{}, {4: 2 * RATE}], ids=["in the ring", "waits for it to drain"])
def test_a_track_that_does_not_open_before_the_next_one_is_no_edit_of_the_queue(monkeypatch, rates):
    """Each edit anywhere took the next track for one overtaken, and it was
    opened and decoded again."""
    deck = Deck(monkeypatch, rates=rates, bad=(3,))
    assert deck.opened == ([2, 4] if not rates else [2])
    probed = []
    real = engine_mod._probe
    monkeypatch.setattr(engine_mod, "_probe", lambda src: probed.append(src) or real(src))
    deck.edited(lambda q: q.append([_new(1)]))
    deck.edited(lambda q: q.remove(1))
    assert not probed
    deck.hears(1000)
    deck.e._advance()
    assert deck.opened == [2, 4] and deck.at == ("playing", 3, 0.0)
    deck.edited(lambda q: q.remove(3))
    assert deck.opened == [2, 4, 5]


def test_two_removals_before_the_loop_looks_start_what_took_the_place(monkeypatch):
    deck = Deck(monkeypatch)
    deck.edited(lambda q: (q.remove(2), q.remove(1)))
    assert deck.opened == [2, 3, 3] and deck.at == ("playing", 1, 0.0)


def test_a_step_counts_from_the_track_that_plays_where_it_sits_now(monkeypatch):
    """The loop, busy opening a file, has yet to hear of the edit."""
    deck = Deck(monkeypatch)
    b = LocalBackend(lambda s: None, deck.queue, None, exclusive=False)
    b._engine, asked = deck.e, []
    monkeypatch.setattr(deck.e, "post", lambda kind, **kw: asked.append((kind, kw["item"])))
    deck.queue.remove(1)
    assert b.next() and b.previous()
    assert asked == [("select", deck.slots[2]), ("select", deck.slots[1])]
    deck.queue.replace([])
    assert b.next() is None and b.previous() is None        # nothing to go to, and nothing refused


def test_the_queue_ends_where_the_tracks_after_the_playing_one_are_removed(monkeypatch):
    deck = Deck(monkeypatch)
    deck.edited(lambda q: [q.remove(3) for _ in range(3)])
    assert deck.hears(3000) == [2]
    deck.e._advance()
    assert deck.at[0] == "stopped" and deck.opened == [2, 3]


def test_a_next_track_the_card_already_reads_gives_way_as_the_playing_one(monkeypatch):
    """Removed after the card went on to it, before the loop's own look."""
    deck = Deck(monkeypatch)
    assert deck.hears(1200) == [2, 3]
    deck.edited(lambda q: q.remove(3))
    assert deck.opened == [2, 3, 4] and deck.at == ("playing", 3, 0.0)
    assert deck.hears(100) == [4]


def _sought_to_its_end(monkeypatch):
    """The third track sounds; the second, before it, was sought to its end."""
    deck = Deck(monkeypatch)
    deck.e._handle(engine_mod.Command("seek", seconds=2.0))
    deck.ends()
    deck.ends()
    assert deck.opened == [2, 3, 2, 3, 4]
    return deck


def _cut_short(monkeypatch):
    """The third track sounds; the file before it opened and held no sound,
    lined up with it behind the first."""
    deck = Deck(monkeypatch, silent=(2,))
    deck.e._handle(engine_mod.Command("select", item=deck.slots[0]))
    deck.ends()
    deck.ends()
    deck.ends()
    assert deck.opened == [2, 3, 1, 2, 3, 4] and deck.hears(2000) == [1]
    return deck


@pytest.mark.parametrize("paused", [False, True])
@pytest.mark.parametrize("silent", [_sought_to_its_end, _cut_short])
@pytest.mark.parametrize("edit, plays, slot", [
    (lambda q: q.append([_new(1)]), 4, 3),
    (lambda q: q.remove(4), 5, 3),
    (lambda q: q.remove(2), 4, 2),
    (lambda q: q.insert_after(3, [_new(1)]), 1, 3),
    (lambda q: q.reorder([q.item_at(n) for n in (1, 2, 3, 5, 4)]), 5, 3),
], ids=["one more", "the next goes", "the silent one goes", "play next", "a new order"])
def test_an_edit_after_a_track_that_gave_no_sound_stops_nothing(monkeypatch, silent, edit, plays, slot, paused):
    """The silent track has the start frame of the one after it, and stayed
    the first of the ring: any edit took the playing track for the one that
    follows, looked again and again, and ended in "internal player error"."""
    deck = silent(monkeypatch)
    deck.e._advance()
    assert deck.at == ("playing", 3, 0.0) and deck.hears(500) == [3]
    if paused:
        deck.e._state = "paused"
    deck.edited(edit)
    deck.e._state = "playing"
    assert deck.hears(500) == [3]
    deck.e._advance()
    deck.e._emit_status()
    assert deck.at == ("playing", slot, 1.0)
    deck.ends()
    assert deck.hears(1500) == [3, plays]
    deck.e._advance()
    assert deck.at == ("playing", slot + 1, 0.5)


def test_what_took_the_place_of_a_track_behind_a_silent_one_plays(monkeypatch):
    """The silent track is among those before the playing one: left out, a
    removal of the playing one began it again."""
    deck = _cut_short(monkeypatch)
    deck.hears(500)
    deck.e._advance()
    deck.edited(lambda q: q.remove(3))
    assert deck.opened[6:] == [4] and deck.at == ("playing", 3, 0.0)


@pytest.mark.parametrize("silent", [(), (4,), (3, 4, 5), (3, 4, 5, 6, 7)])
@pytest.mark.parametrize("edit", [
    lambda q: q.remove(3),
    lambda q: q.insert_after(2, [_new(1)]),
    lambda q: q.reorder([q.item_at(n) for n in (7, 2, 6, 5, 4, 3, 1)]),
    lambda q: [q.remove(3) for _ in range(5)],
], ids=["the next goes", "play next", "a new order", "all that follow go"])
def test_a_card_that_reads_on_under_an_edit_is_followed_track_by_track(monkeypatch, silent, edit):
    """At each look the card has begun the very track to be taken back. It is
    the playing one then, and the look goes on from there: a list of so many
    tracks has no more looks than that, whatever their starts are."""
    deck = Deck(monkeypatch, tracks=7, silent=silent)
    while deck.e._ffmpeg is not None and len(deck.opened) < 6:
        deck.ends()
    looks, held = [], len(deck.e._boundaries)

    def rewind(frame, stop):
        looks.append(frame)
        assert len(looks) < held
        return False
    monkeypatch.setattr(deck.e._ring, "rewind", rewind)
    deck.edited(edit)
    assert looks and deck.at[0] == "playing"


def test_a_silent_track_the_card_passes_under_the_edit_that_removes_it_starts_nothing_again(monkeypatch):
    """The card goes on over it to the one behind between the loop's look and
    the taking back: that one plays on."""
    deck = Deck(monkeypatch, silent=(3,))
    deck.ends()
    assert deck.opened == [2, 3, 4]
    ring, rewind, heard = deck.e._ring, deck.e._ring.rewind, []
    monkeypatch.setattr(ring, "rewind", lambda *a: (heard.append(deck.hears(1200)), rewind(*a))[1])
    deck.edited(lambda q: q.remove(3))
    assert heard == [[2, 4]] and deck.opened == [2, 3, 4] and deck.at == ("playing", 3, 0.2)


def test_the_second_said_is_the_playing_tracks_wherever_it_sits_by_then(monkeypatch):
    """The queue edited once more as the loop takes the edit before in: the
    second was looked for by the slot's number, and found 0 — a play from the
    top, a second listen."""
    deck = Deck(monkeypatch)
    renumber = deck.e._renumber
    monkeypatch.setattr(deck.e, "_renumber", lambda: (renumber(), deck.queue.remove(1)))
    deck.edited(lambda q: q.append([_new(1)]))
    assert deck.at == ("playing", 1, 1.0)


def test_a_track_that_waits_for_the_ring_to_drain_is_found_where_it_sits_then(monkeypatch):
    """Another rate: started once the ring is empty, at the number it had."""
    deck = Deck(monkeypatch, rates={3: 2 * RATE})
    assert deck.opened == [2]
    deck.edited(lambda q: q.remove(1))
    deck.hears(1000)
    deck.e._advance()
    assert deck.opened == [2, 3] and deck.at == ("playing", 2, 0.0)


def test_a_decoder_told_to_stop_writes_nothing_after_the_ring_went_back():
    ring, stop = engine_mod._Ring(100, 2), threading.Event()
    assert ring.write(np.ones((60, 2), dtype=np.int32), stop) == 60
    ring.closed = True
    assert ring.rewind(40, stop) and stop.is_set() and not ring.closed
    assert ring.write(np.ones((10, 2), dtype=np.int32), stop) == 0 and ring.available_read() == 40
    ring.read_into(np.zeros((41, 2), dtype=np.int32))
    stop.clear()
    assert ring.write(np.ones((10, 2), dtype=np.int32), stop) == 10
    ring.read_into(np.zeros((1, 2), dtype=np.int32))
    assert not ring.rewind(40, stop) and not stop.is_set() and ring.available_read() == 9
