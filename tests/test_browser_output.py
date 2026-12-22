"""The browser output ("This device", playback.browser_backend) at its node's
side: the tab's <audio> plays, the node follows it by its events and tells it
by its channel. The page's side is tests/test_browser_output_js.py. No browser
and no database here."""

import sys

import pytest

from tests.conftest import REPO_ROOT

if str(REPO_ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "backend"))

pytest.importorskip("sqlalchemy")
import media_urls  # noqa: E402
from playback.browser_backend import BrowserBackend  # noqa: E402
from playback.manager import PlaybackManager  # noqa: E402
from playback.queue import QueueItem  # noqa: E402

LENGTH = 200.0


def _file(n: int) -> QueueItem:
    return QueueItem(track_id=f"t{n}", media_file_id=n,
                     source={"kind": "file", "path": f"/music/{n}.flac", "format": "FLAC"},
                     title=f"T{n}", artist="A", duration_seconds=LENGTH)


class _Loop:
    """The channel's event loop: a push lands at once."""

    @staticmethod
    def call_soon_threadsafe(fn, *args):
        fn(*args)


class Tab:
    """A renderer tab as the node sees one: the channel it opens and what it
    was told on it, and the events it posts, counted."""

    def __init__(self, output, name: str = "tab-1"):
        self.output, self.name = output, name
        self.told: list = []
        self.seq = 0

    def put_nowait(self, directive):
        self.told.append(directive)

    def attach(self, **holds):
        """Its channel opens, and says what the tab holds."""
        self.output.b.attach_tab(self.name, self, _Loop, **({"holds": self._state(**holds)} if holds else {}))
        return self

    def drop(self):
        self.output.b.detach_tab(self.name, self)

    def _state(self, event, slot, at, epoch, media=None, seq=None):
        self.seq += 1
        return {"event": event, "position": at, "duration": LENGTH, "queue_index": slot, "epoch": epoch,
                "seq": self.seq if seq is None else seq, "media": media}

    def post(self, event, slot, at, epoch=None, **more):
        state = self._state(event, slot, at, self.output.b._epoch if epoch is None else epoch, **more)
        state.pop("media")
        return self.output.b.on_client_event(self.name, **state)

    def take(self) -> list:
        """What it was told since the last look, in short."""
        told, self.told = self.told, []
        return [(d["cmd"], *(d[k] for k in ("queue_index", "play", "position") if k in d)) for d in told]


class Output:
    """The browser output of a node with a queue: the real manager and
    backend. `restart()` is the node's: a new process, the queue restored."""

    def __init__(self, monkeypatch, items):
        self.monkeypatch, self.items = monkeypatch, items
        self.restart()

    def restart(self):
        self.mgr = PlaybackManager()
        self.monkeypatch.setattr(self.mgr, "_schedule_persist", lambda: None)
        self.monkeypatch.setattr(self.mgr.lane, "maintain", lambda: None)
        self.mgr.queue.replace(self.items)
        self.b = BrowserBackend(emit=self.mgr._on_backend_status, queue=self.mgr.queue)
        self.mgr._active = self.b
        self.b.start()

    def said(self) -> tuple:
        st = self.mgr.latest_status
        return st.get("state"), st.get("track_index"), st.get("position")


@pytest.fixture
def output(monkeypatch):
    import routers.settings as settings_router
    from playback import browser_backend, tracker
    monkeypatch.setattr(settings_router, "_read", lambda key: None)
    monkeypatch.setattr(media_urls, "signed_media_url", lambda kind, ident, q=None: f"/m/{kind}/{ident}")
    monkeypatch.setattr(browser_backend, "_DISCONNECT_GRACE_S", 60.0)
    monkeypatch.setattr(tracker, "_save_play_session", lambda s: None)
    monkeypatch.setattr(tracker, "_lastfm_report", lambda *a, **k: True)
    monkeypatch.setattr(tracker, "_first_play_said", True)
    monkeypatch.setattr(tracker, "_play_session", None)
    monkeypatch.setattr(tracker, "_last_heard", None)
    made = Output(monkeypatch, [_file(n) for n in range(1, 7)])
    yield made
    made.b._cancel_grace()


def test_a_later_start_ends_the_one_parked_before_it(output):
    """A tap on a slot whose stream is still coming parks a start; a tap on
    another, which plays, is the person's newer word. The parked one stayed:
    the tab's next reconnect, an hour later or a second, started it over what
    played."""
    streamed = output.items[1]
    streamed.play = {"kind": "pending"}
    tab = Tab(output).attach()
    assert output.b.select(2) and output.said() == ("loading", 2, 0.0)
    assert output.b.select(3)
    tab.post("playing", 3, 1.0)
    streamed.play = {"kind": "proxy", "token": "tok"}
    tab.take()
    tab.drop()
    tab.attach()
    assert not [d for d in tab.told if d["cmd"] == "load" and d["play"]], tab.told
    assert output.b._index == 3


# -- a node restarted under a playing tab, and a channel that dropped (B-552) ---

def _playing(output, slot=2, at=40.0) -> Tab:
    """A tab that plays `slot` at `at`."""
    tab = Tab(output).attach()
    assert output.b.select(slot)
    tab.post("playing", slot, at)
    tab.take()
    assert output.said() == ("playing", slot, at)
    return tab


def _restarted(output, **more):
    """The node's restart under a tab that plays slot 2 at 0:40."""
    tab = _playing(output)
    epoch = output.b._epoch
    output.restart()
    return tab, {"slot": 2, "at": 42.0, "epoch": epoch, "media": "f2", **more}


def test_a_node_back_under_a_paused_tab_takes_its_slot_and_second_and_starts_nothing(output):
    """Paused in the tab while the node was down: the node stood on no slot,
    and another page's Play started its queue from the first track. The tab
    says what it holds as its channel opens; nothing starts by itself, and
    Play goes on from the same second."""
    tab, holds = _restarted(output)
    assert output.said()[0] == "stopped"
    tab.attach(event="paused", **holds)
    assert output.said() == ("paused", 2, 42.0) and tab.take() == []
    assert output.b.play()
    assert tab.take() == [("play",)]


def test_a_tab_whose_stream_broke_with_the_node_plays_on_from_its_second(output):
    tab, holds = _restarted(output)
    tab.attach(event="error", **holds)
    assert output.said() == ("stopped", 2, 42.0) and tab.take() == []
    assert output.b.play()
    assert tab.take() == [("load", 2, True, 42.0)]


@pytest.mark.parametrize("word, told, said", [
    (lambda b: b.pause(), [("pause",)], ("paused", 2, 42.0)),
    (lambda b: b.stop(), [("stop",)], ("stopped", 2, 0.0)),
    (lambda b: b.seek(90), [("seek", 90)], ("playing", 2, 90.0)),
    (lambda b: b.seek(90) and b.pause(), [("seek", 90), ("pause",)], ("paused", 2, 90.0)),
    (lambda b: b.pause() and b.stop(), [("stop",)], ("stopped", 2, 0.0)),
    (lambda b: b.pause() and b.play(), [("play",)], ("playing", 2, 42.0)),
    (lambda b: b.seek(90) and b.play(), [("seek", 90), ("play",)], ("playing", 2, 90.0)),
    (lambda b: b.play() and b.pause(), [("pause",)], ("paused", 2, 42.0)),
    (lambda b: b.set_volume(30), [("volume",)], ("playing", 2, 42.0)),
], ids=["pause", "stop", "seek", "seek-pause", "pause-stop", "pause-play", "seek-play", "play-pause", "volume"])
def test_a_word_said_while_no_tab_is_attached_reaches_the_tab_that_comes_back(output, word, told, said):
    """The node back from a restart answered another page's Pause with
    success and told it to nobody: the music went on. It is kept for the tab
    that plays, as a start is, the newest word standing."""
    tab, holds = _restarted(output)
    assert word(output.b)
    tab.attach(event="timeupdate", **holds)
    assert tab.take() == told and output.said() == said
    tab.drop()
    tab.attach(event="paused", **holds)
    assert not {cmd for cmd, *_ in tab.take()} & {"pause", "stop", "seek", "play", "volume"}     # once


def test_a_tap_on_another_track_before_the_tab_is_back_starts_it_from_its_start(output):
    """A start of another slot is the newest word: the tab leaves its track,
    and the start is at the second it was asked at, never the tab's."""
    tab, holds = _restarted(output)
    assert output.b.pause() and output.b.select(4)
    tab.attach(event="timeupdate", **holds)
    assert tab.take() == [("load", 4, True, 0.0)] and output.said() == ("playing", 4, 0.0)
    assert tab.post("timeupdate", 2, 43.0, epoch=holds["epoch"]) is None        # the old track's last tick
    assert output.said() == ("playing", 4, 0.0)


def test_a_page_loaded_afresh_is_primed_where_the_words_left_the_node(output):
    """A tab that holds no track has nothing to pause: the node's own slot and
    second say it all."""
    tab = _playing(output)
    tab.drop()
    assert output.b.seek(90) and output.b.pause() and output.b.set_volume(30)
    tab.attach()
    assert tab.take() == [("volume",), ("load", 2, False, 90.0)] and output.said() == ("paused", 2, 90.0)


def test_a_pause_while_the_channel_is_down_says_no_missing_device(output):
    """The pages were told "no playback device" of a tab that played on."""
    tab = _playing(output)
    tab.drop()
    assert output.b.pause()
    assert output.said()[0] == "paused" and "error" not in output.mgr.latest_status
    tab.post("timeupdate", 2, 41.0)
    assert output.said() == ("playing", 2, 41.0) and "error" not in output.mgr.latest_status
    tab.attach(event="timeupdate", slot=2, at=41.5, epoch=output.b._epoch, media="f2")
    assert ("pause",) in tab.take()


def test_a_tab_that_moved_on_while_its_channel_was_down_is_not_taken_back(output):
    """The channel dropped, the tab advanced by its own list and the node
    missed it: primed with the node's slot, the playing tab was cut and put
    back on the track before, paused."""
    tab = _playing(output)
    tab.drop()
    tab.attach(event="timeupdate", slot=3, at=5.0, epoch=output.b._epoch, media="f3")
    assert [cmd for cmd, *_ in tab.take()] == ["queue"]
    assert output.said() == ("playing", 3, 5.0)


def test_a_tab_that_missed_an_edit_of_the_queue_stands_where_its_track_does(output):
    tab = _playing(output, slot=3)
    tab.drop()
    assert output.mgr.remove(1)
    tab.attach(event="paused", slot=3, at=50.0, epoch=output.b._epoch, media="f3")
    assert output.said() == ("paused", 2, 50.0)
    assert [cmd for cmd, *_ in tab.take()] == ["queue"]


def test_a_tick_that_lands_after_the_pause_made_after_it_says_nothing(output):
    """Two requests of one moment on two connections: the tab's Pause is its
    event alone, and "playing" said over it stood until the next Play."""
    tab = _playing(output)
    tab.post("paused", 2, 41.2, seq=9)
    tab.post("timeupdate", 2, 41.1, seq=8)
    assert output.said() == ("paused", 2, 41.2)


def test_a_page_reloaded_before_its_stream_is_back_keeps_its_second(output):
    """A restart under a streamed album: its slots wait for their streams
    again. A page loaded then was primed with no address at all, whose error
    set the second to 0."""
    tab, holds = _restarted(output, media="ptok")
    streamed = output.items[1]
    streamed.play = {"kind": "pending"}
    tab.attach(event="paused", **holds)
    tab.drop()
    assert Tab(output).attach().take() == []
    assert output.said() == ("stopped", 2, 42.0)
    assert output.mgr.latest_status["resume"] == {"index": 2, "position": 42.0}
    assert output.b.play() and output.said() == ("loading", 2, 42.0)


def test_the_channels_address_says_what_the_tab_holds(output, monkeypatch):
    """The route: the page's query is the tab's word, typed; without a track
    it holds nothing."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import routers.player as player
    seen = []

    class Backend:
        id = "browser"

        def attach_tab(self, tab, channel, loop, holds=None):
            seen.append((tab, holds))
            channel.put_nowait({"cmd": "released"})      # ends the stream

        def detach_tab(self, tab, channel):
            pass

    monkeypatch.setattr(player, "_browser_backend", lambda: Backend())
    app = FastAPI()
    app.include_router(player.router)
    path = next(r.path for r in player.router.routes if r.path.endswith("/browser/channel"))
    client = TestClient(app)
    assert client.get(path, params={"tab": "t"}).status_code == 200
    assert client.get(path, params={"tab": "t", "event": "paused", "media": "f2", "position": "42.5",
                                    "duration": "200", "queue_index": "2", "epoch": "7", "seq": "3"}).status_code == 200
    assert seen == [("t", None), ("t", {"event": "paused", "media": "f2", "position": 42.5, "duration": 200.0,
                                        "queue_index": 2, "epoch": 7, "seq": 3})]


# -- a start that waits for its stream over a track that plays on (B-552) -------

@pytest.fixture
def heard(output, monkeypatch):
    """What the listen and the one-listen ledger are told: each write, in
    order. Every stream is a demo channel's, whose full listen is spent once."""
    import types

    from playback import tracker
    from streaming import demo, service
    said = []
    monkeypatch.setattr(tracker, "_save_play_session",
                        lambda s: said.append(("listen", s.track_id, round(s.max_position))))
    channel = types.SimpleNamespace(manifest=types.SimpleNamespace(demo_limited=True))
    monkeypatch.setattr(service, "get_provider", lambda name: channel if name == "demo" else None)
    monkeypatch.setattr(service, "get_proxy", lambda: None)
    monkeypatch.setattr(demo, "mark_consumed", lambda track, provider: said.append(("spent", track)))
    monkeypatch.setattr(demo, "_watch", None)
    output.mgr.subscribe_status(demo.status_observer)

    def told():
        assert tracker.written(10)
        out, said[:] = list(said), []
        return out
    return told


def _coming(output, slot) -> QueueItem:
    """The slot's own copy is not here: its stream is on its way."""
    item = output.items[slot - 1]
    item.play, item.provider = {"kind": "pending"}, "demo"
    return item


def _lands(output, item):
    item.play = {"kind": "proxy", "token": f"tok-{item.track_id}", "lane": True}
    output.b.slot_ready(output.mgr.queue.index_of(item), item)


def _fails(output, item, code="not_found"):
    from playback.substitute import REASONS
    item.play = {"kind": "unplayable", "reason": REASONS[code], "code": code, "lane": True}
    output.b.slot_ready(output.mgr.queue.index_of(item), item)


def _waiting(output, slot=3):
    """Slot 2 plays at 0:40 and the person taps `slot`, whose stream is on
    its way."""
    item = _coming(output, slot)
    tab = _playing(output)
    assert output.b.select(slot)
    assert output.said() == ("loading", slot, 0.0)
    tab.take()
    return tab, item


def test_a_tap_on_a_stream_still_coming_starts_it_when_it_lands(output, heard):
    """The tab's next tick, a second after the tap, moved the node back to
    the track that still sounded; the stream landed and nothing started. The
    page keeps the start; the listen goes on to where the old track was
    heard."""
    tab, item = _waiting(output)
    for at in (41.0, 60.0, 75.0):
        tab.post("timeupdate", 2, at)
        assert output.said() == ("loading", 3, 0.0)
    assert heard() == []
    _lands(output, item)
    assert tab.take() == [("load", 3, True, 0.0)] and output.said() == ("playing", 3, 0.0)
    assert heard() == [("listen", "t2", 75)]


def test_a_new_queue_whose_first_stream_is_coming_starts_over_what_plays(output, heard):
    """Play of a streamed album over music: the old track's slot number names
    another track in the new queue, and what it sounded was taken for it."""
    tab = _playing(output)
    first = _file(11)
    first.play, first.provider = {"kind": "pending"}, "demo"
    with output.mgr.queue.mutation():
        output.mgr.queue.replace([first, _file(12), _file(13)])
    output.b.queue_changed("replace", play=True)
    tab.take()
    tab.post("timeupdate", 2, 70.0)
    assert output.said() == ("loading", 1, 0.0) and heard() == []
    _lands(output, first)
    assert tab.take() == [("load", 1, True, 0.0)]
    assert heard() == [("listen", "t2", 70)]


def test_nothing_starts_between_the_old_tracks_end_and_the_start_that_waits(output, heard):
    item = _coming(output, 3)
    tab = _playing(output)
    assert output.b.select(3)
    (told,) = tab.told
    assert told["cmd"] == "queue" and told["waits"] is True         # the tab's own list is held back
    tab.take()
    tab.post("timeupdate", 2, 199.0)
    assert tab.post("ended", 2, 200.0) is None
    assert output.said() == ("loading", 3, 0.0) and heard() == [("listen", "t2", 199)]
    assert tab.take() == []
    _lands(output, item)
    assert tab.take() == [("load", 3, True, 0.0)] and output.said() == ("playing", 3, 0.0)


def test_the_old_tracks_error_ends_it_and_not_the_start(output, heard):
    tab, item = _waiting(output)
    tab.post("error", 2, 50.0)
    assert output.said() == ("loading", 3, 0.0) and heard() == [("listen", "t2", 40)]
    _lands(output, item)
    assert tab.take() == [("load", 3, True, 0.0)]


def test_a_demo_listen_heard_to_its_line_under_a_wait_is_spent(output, heard):
    """The old track is a stream of the demo channel: its one full listen is
    spent where it was really heard to the line, wait or not."""
    old = _coming(output, 2)
    old.play = {"kind": "proxy", "token": "tok-old", "lane": True}
    tab, item = _waiting(output)
    tab.post("timeupdate", 2, 120.0)
    assert heard() == []
    tab.post("timeupdate", 2, 185.0)
    assert heard() == [("spent", "t2")]
    _lands(output, item)
    assert heard() == [("listen", "t2", 185)]


def test_a_pause_while_a_start_waits_drops_it_and_stands_on_what_played(output, heard):
    tab, item = _waiting(output)
    tab.post("timeupdate", 2, 47.0)
    tab.post("paused", 2, 48.0)                      # the tab's own, before the route's word
    assert output.b.pause()
    assert output.said() == ("paused", 2, 48.0)
    assert [cmd for cmd, *_ in tab.take()] == ["pause", "queue"] and not tab.told
    _lands(output, item)
    assert tab.take() == [] and output.said() == ("paused", 2, 48.0)
    assert output.b.play() and tab.take() == [("play",)]
    assert heard() == []


def test_a_stop_while_a_start_waits_drops_it(output, heard):
    tab, item = _waiting(output)
    assert output.b.stop() and output.said()[0] == "stopped"
    _lands(output, item)
    assert tab.take() == [("stop",)] and heard() == [("listen", "t2", 40)]


def test_a_pause_of_a_wait_with_nothing_playing_leaves_play_to_start_it(output):
    """Play then sent "play" to an element that held nothing."""
    item = _coming(output, 3)
    tab = Tab(output).attach()
    assert output.b.select(3) and output.b.pause()
    assert output.said() == ("paused", 3, 0.0)
    tab.take()
    assert output.b.play() and output.said() == ("loading", 3, 0.0)
    _lands(output, item)
    assert tab.take() == [("load", 3, True, 0.0)]


@pytest.mark.parametrize("code, words", [
    ("not_found", "Doesn't stream here — no streaming source has it"),
    ("heard", "Heard in full — it streams once")])
def test_a_last_slot_whose_stream_fails_leaves_what_played(output, heard, code, words):
    """The spinner stood for good, and took no tap; the reason named an
    HQPlayer's library that had no part in it."""
    tab, item = _waiting(output, slot=6)
    tab.post("timeupdate", 2, 50.0)
    _fails(output, item, code)
    assert output.said() == ("playing", 2, 50.0) and output.mgr.latest_status["error"] == words
    told = tab.told
    assert [d["cmd"] for d in told] == ["queue"] and "waits" not in told[0]
    tab.post("timeupdate", 2, 51.0)
    assert output.said() == ("playing", 2, 51.0) and heard() == []


def test_a_last_slot_whose_stream_fails_over_silence_is_stopped(output):
    item = _coming(output, 6)
    Tab(output).attach()
    assert output.b.select(6)
    _fails(output, item)
    assert output.said()[0] == "stopped"
    assert output.mgr.latest_status["error"] == "Doesn't stream here — no streaming source has it"


def test_a_stream_that_fails_with_more_after_it_walks_on(output):
    tab, item = _waiting(output)
    _fails(output, item)
    assert tab.take() == [("load", 4, True, 0.0)] and output.said() == ("playing", 4, 0.0)


def test_a_phone_that_moved_on_by_its_own_list_is_heard_and_the_start_stays_next(output, heard):
    """A phone in a pocket, its channel dead, never heard that nothing
    follows: at its track's end it plays the next of its own list. That track
    is what sounds, and is counted; the answer says nothing follows it; its
    end brings the start in the answer, for no channel may open for long."""
    item = _coming(output, 5)
    tab = _playing(output)
    tab.drop()
    assert output.b.select(5)
    tab.post("timeupdate", 2, 199.0)
    answer = tab.post("advanced", 3, 0.0)
    assert answer["waits"] is True and "directive" not in answer
    assert heard() == [("listen", "t2", 199)]
    tab.post("timeupdate", 3, 120.0)
    assert output.mgr.latest_status["track_index"] == 5
    item.play = {"kind": "proxy", "token": "tok", "lane": True}
    output.b.slot_ready(5, item)
    answer = tab.post("ended", 3, 200.0)["directive"]
    assert (answer["cmd"], answer["queue_index"], answer["play"], answer["epoch"]) == ("load", 5, True, output.b._epoch)
    assert output.said() == ("playing", 5, 0.0) and heard() == [("listen", "t3", 120)]
    tab.attach(event="timeupdate", slot=5, at=1.0, epoch=output.b._epoch, media="ptok")
    assert [cmd for cmd, *_ in tab.take()] == ["queue"]         # once


def test_a_tab_that_reconnects_under_a_wait_keeps_both(output, heard):
    tab, item = _waiting(output)
    tab.drop()
    tab.attach(event="timeupdate", slot=2, at=60.0, epoch=output.b._epoch, media="f2")
    assert output.said() == ("loading", 3, 0.0) and tab.told[-1]["waits"] is True
    tab.take()
    _lands(output, item)
    assert tab.take() == [("load", 3, True, 0.0)] and heard() == [("listen", "t2", 60)]


def test_a_seek_while_a_start_waits_is_of_the_start(output):
    """The page shows the slot that will start: the second sought is its own,
    not one of the track that plays out."""
    tab, item = _waiting(output)
    assert output.b.seek(30) and output.said() == ("loading", 3, 30.0) and tab.take() == []
    _lands(output, item)
    assert tab.take() == [("load", 3, True, 30.0)]


def test_a_queue_edit_under_a_wait_moves_both(output):
    tab, item = _waiting(output)
    assert output.mgr.remove(1)
    assert output.said()[:2] == ("loading", 2) and tab.told[-1]["waits"] is True
    tab.post("timeupdate", 1, 55.0)                  # the tab found its track under its new number
    assert output.b.pause() and output.said() == ("paused", 1, 55.0)


def test_a_tick_of_the_old_track_that_meets_the_start_moves_nothing(output, heard, monkeypatch):
    """The stream lands on the lane's thread while the tab's tick is being
    heard on another: told apart by the start's own epoch, under one lock."""
    tab, item = _waiting(output)
    item.play = {"kind": "proxy", "token": "tok", "lane": True}
    queue, read = output.mgr.queue, output.mgr.queue.item_at

    def landing(index):
        monkeypatch.setattr(queue, "item_at", read)
        output.b.slot_ready(3, item)
        return read(index)
    monkeypatch.setattr(queue, "item_at", landing)
    tab.post("timeupdate", 2, 61.0)
    assert output.said() == ("playing", 3, 0.0) and heard() == [("listen", "t2", 40)]
    tab.post("timeupdate", 3, 1.0)
    assert output.said() == ("playing", 3, 1.0) and heard() == []
