"""The browser output ("This device", playback.browser_backend) at its node's
side: the tab's <audio> plays, the node follows it by its events and tells it
by its channel. The page's side is tests/test_browser_output_js.py. No browser
and no database here."""

import asyncio
import sys
import threading
from types import SimpleNamespace

import psycopg2
import pytest
from psycopg2.pool import PoolError

from tests.conftest import REPO_ROOT

if str(REPO_ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "backend"))

pytest.importorskip("sqlalchemy")
import media_urls  # noqa: E402
from playback.base import SlotPlays  # noqa: E402
from playback.browser_backend import BrowserBackend  # noqa: E402
from playback.manager import PlaybackManager  # noqa: E402
from playback.queue import QueueItem  # noqa: E402

LENGTH = 200.0
_SIGNED = media_urls.signed_media_url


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
    was told on it, and the events it posts, counted. `hears`: its channel
    brings what it is told — a dead one does not, with no word to the node."""

    def __init__(self, output, name: str = "tab-1"):
        self.output, self.name = output, name
        self.told: list = []
        self.seq = self.took = 0
        self.hears = True

    def put_nowait(self, directive):
        self.told.append(directive)
        if self.hears:
            self._comes_to(directive)

    def _comes_to(self, told):
        self.took = max(self.took, told.get("n", 0))

    def attach(self, claims=True, volume=None, **holds):
        """Its channel opens, and says what the tab holds; `claims`: a person
        picked the tab, else it only comes back."""
        self.hears = True
        self.output.b.attach_tab(self.name, self, _Loop, claims=claims, volume=volume, took=self.took,
                                 **({"holds": self._state(**holds)} if holds else {}))
        return self

    def drop(self):
        self.output.b.detach_tab(self.name, self)

    def _state(self, event, slot, at, epoch, media=None, seq=None, **more):
        self.seq += 1
        return {"event": event, "position": at, "duration": LENGTH, "queue_index": slot, "epoch": epoch,
                "seq": self.seq if seq is None else seq, "media": media or f"f{slot}", **more}

    def post(self, event, slot, at, epoch=None, **more):
        """Its event, and the answer, which it takes; the words' numbers left out."""
        state = self._state(event, slot, at, self.output.b._epoch if epoch is None else epoch, **more)
        answer = self.output.b.on_client_event(self.name, took=self.took, **state) or {}
        for told in (answer, answer.get("directive", {})):
            self._comes_to(told)
        return {k: {w: v for w, v in d.items() if w != "n"} if k == "directive" else d
                for k, d in answer.items() if k != "n"} or None

    def take(self) -> list:
        """What it was told since the last look, in short."""
        told, self.told = self.told, []
        return [(d["cmd"], *(d[k] for k in ("queue_index", "play", "position") if k in d)) for d in told]

    def words(self) -> list:
        """The same, but for the queue's list, which says nothing of what plays."""
        return [d for d in self.take() if d[0] != "queue"]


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


def _taken_out_as_it_begins(output, slot: int) -> None:
    """A removal takes no track that plays (SlotPlays): the one way left for
    it to leave is a word of its tab's heard between the removal's look and
    its commit."""
    output.mgr.queue.remove(slot)
    output.b.queue_changed("remove")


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


def test_a_tab_that_comes_as_the_output_is_let_go_is_told_so(output):
    """Another output was picked while the tab's channel waited its turn."""
    output.b.shutdown()
    tab = Tab(output).attach()
    assert tab.take() == [("released",)] and not output.b.renderer_attached


# -- a node restarted under a playing tab, and a channel that dropped (B-552) ---

# Another page's word in the answer to an event of a tab that has not come to it
_PAUSE, _STOP, _PLAY = ({"directive": {"cmd": word}} for word in ("pause", "stop", "play"))


def _playing(output, slot=2, at=40.0, media=None) -> Tab:
    """A tab that plays `slot` at `at`."""
    tab = Tab(output).attach()
    assert output.b.select(slot)
    tab.post("playing", slot, at, media=media)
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
    assert output.said() == ("paused", 2, 42.0) and tab.words() == []
    assert output.b.play()
    assert tab.take() == [("play",)]


def test_a_tab_whose_stream_broke_with_the_node_plays_on_from_its_second(output):
    tab, holds = _restarted(output)
    tab.attach(event="error", **holds)
    assert output.said() == ("stopped", 2, 42.0) and tab.words() == []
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
    (lambda b: b.stop() and b.play(), [("stop",), ("load", 2, True, 0.0)], ("playing", 2, 0.0)),
    (lambda b: b.set_volume(30), [("volume",)], ("playing", 2, 42.0)),
], ids=["pause", "stop", "seek", "seek-pause", "pause-stop", "pause-play", "seek-play", "play-pause", "stop-play", "volume"])
def test_a_word_said_while_no_tab_is_attached_reaches_the_tab_that_comes_back(output, word, told, said):
    """The node back from a restart answered another page's Pause with
    success and told it to nobody: the music went on. It is kept for the tab
    that plays, as a start is, the newest word standing."""
    tab, holds = _restarted(output)
    assert word(output.b)
    tab.attach(event="timeupdate", **holds)
    assert tab.words() == told and output.said() == said
    tab.drop()
    tab.attach(event="paused", **{**holds, "epoch": output.b._epoch})
    assert not {cmd for cmd, *_ in tab.take()} & {"pause", "stop", "seek", "play", "volume"}     # once


def test_a_tap_on_another_track_before_the_tab_is_back_starts_it_from_its_start(output):
    """A start of another slot is the newest word: the tab leaves its track,
    and the start is at the second it was asked at, never the tab's."""
    tab, holds = _restarted(output)
    assert output.b.pause() and output.b.select(4)
    tab.attach(event="timeupdate", **holds)
    assert tab.take() == [("load", 4, True, 0.0)] and output.said() == ("playing", 4, 0.0)
    tab.post("timeupdate", 2, 43.0, epoch=holds["epoch"])           # the old track's last tick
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
    tab.attach(event="timeupdate", slot=2, at=41.5, epoch=output.b._epoch, media="f2")
    assert ("pause",) in tab.take()
    assert output.said()[0] == "paused" and "error" not in output.mgr.latest_status


def test_a_tab_that_moved_on_while_its_channel_was_down_is_not_taken_back(output):
    """The channel dropped, the tab advanced by its own list and the node
    missed it: primed with the node's slot, the playing tab was cut and put
    back on the track before, paused."""
    tab = _playing(output)
    tab.drop()
    tab.attach(event="timeupdate", slot=3, at=5.0, epoch=output.b._epoch, media="f3")
    assert [cmd for cmd, *_ in tab.take()] == ["queue"]
    assert output.said() == ("playing", 3, 5.0)


def _stays(output, tab, slot) -> None:
    """The slot is the one that plays, and no removal takes it: the tab is
    told nothing, the queue and the status stand."""
    said, held = output.said(), output.mgr.queue.snapshot()
    with pytest.raises(SlotPlays):
        output.mgr.remove(slot, held[slot - 1].track_id)
    assert tab.take() == [] and (output.said(), output.mgr.queue.snapshot()) == (said, held)


@pytest.mark.parametrize("slot", [1, 2, 6], ids=["the first", "one amid the queue", "the last"])
@pytest.mark.parametrize("state", ["playing", "paused"])
def test_the_track_a_tab_plays_or_is_paused_on_stays_in_the_queue(output, listens, state, slot):
    """The owner's rule of 2026-12-27. Till then the tab skipped at once, and
    out of the queue's last track it started the one before it from 0:00.
    Its neighbours go, and its number alone moves."""
    tab = _playing(output, slot=slot)
    if state == "paused":
        tab.post("paused", slot, 41.0)
    _stays(output, tab, slot)
    if slot < 6:
        assert output.mgr.remove(slot + 1)
    if slot > 1:
        assert output.mgr.remove(slot - 1)
    at = max(1, slot - 1)
    assert tab.words() == [] and output.said()[:2] == (state, at)
    _stays(output, tab, at)
    assert output.mgr.queue.item_at(at).track_id == f"t{slot}" and listens.rows() == []


def test_the_track_a_tab_waits_for_stays_in_the_queue(output):
    """The track before it ended, and its stream is still to come."""
    tab, item, media = _ends_into(output)
    tab.post("advanced", 3, 0.0, media=media)
    tab.take()
    _stays(output, tab, 3)
    assert output.mgr.remove(2)
    tab.take()
    _lands(output, item)
    tab.post("playing", 2, 1.0, media=media)
    assert tab.words() == [] and output.said() == ("playing", 2, 1.0)


@pytest.mark.parametrize("by", ["a Stop", "a track that did not open"])
def test_the_slot_a_stopped_tab_stood_on_is_removed(output, by):
    """Nothing plays: the page shows what took its place, and Play starts it."""
    tab = _playing(output)
    if by == "a Stop":
        assert output.b.stop()
    else:
        tab.post("error", 2, 41.0)
    assert output.said()[:2] == ("stopped", 2)
    assert output.mgr.remove(2, "t2")
    assert output.said() == ("stopped", 2, 0.0) and output.mgr.latest_status["song"] == "T3"
    tab.take()
    assert output.b.play()
    assert tab.words() == [("load", 2, True, 0.0)]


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
    tab, holds = _restarted(output, media="ptok.t2")
    streamed = output.items[1]
    streamed.play = {"kind": "pending"}
    tab.attach(event="paused", **holds)
    tab.drop()
    assert Tab(output).attach().words() == []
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

        def attach_tab(self, tab, channel, loop, holds=None, *, claims, volume, took):
            seen.append((tab, claims, volume, took, holds))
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
                                    "duration": "200", "queue_index": "2", "epoch": "7", "seq": "3",
                                    "said": "pause", "waits": "11", "claims": "1",
                                    "volume": "30", "took": "12"}).status_code == 200
    assert seen == [("t", False, None, None, None),
                    ("t", True, 30.0, 12, {"event": "paused", "media": "f2", "position": 42.5, "duration": 200.0,
                                        "queue_index": 2, "epoch": 7, "seq": 3, "said": "pause", "waits": 11})]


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


def _waiting(output, slot=3, media=None):
    """Slot 2 plays at 0:40 and the person taps `slot`, whose stream is on
    its way."""
    item = _coming(output, slot)
    tab = _playing(output, media=media)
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
    assert told["cmd"] == "waits" and told["id"]                    # the tab's own list is held back
    tab.take()
    tab.post("timeupdate", 2, 199.0)
    answer = tab.post("ended", 2, 200.0)["directive"]               # the wait is the tab's own from here
    assert (answer["queue_index"], answer["url"], answer["coming"]) == (3, "/m/queued/t3", True)
    assert output.said() == ("loading", 3, 0.0) and heard() == [("listen", "t2", 199)]
    assert tab.take() == []
    _lands(output, item)
    assert tab.words() == [] and output.said() == ("loading", 3, 0.0)
    tab.post("playing", 3, 0.0, media="qt3")
    assert output.said() == ("playing", 3, 0.0)


def test_the_old_tracks_error_ends_it_and_not_the_start(output, heard):
    tab, item = _waiting(output)
    answer = tab.post("error", 2, 50.0)["directive"]
    assert (answer["queue_index"], answer["coming"]) == (3, True)
    assert output.said() == ("loading", 3, 0.0) and heard() == [("listen", "t2", 40)]


def test_a_demo_listen_heard_to_its_line_under_a_wait_is_spent(output, heard):
    """The old track is a stream of the demo channel: its one full listen is
    spent where it was really heard to the line, wait or not."""
    old = _coming(output, 2)
    old.play = {"kind": "proxy", "token": "tok-old", "lane": True}
    tab, item = _waiting(output, media="ptok-old.t2")
    tab.post("timeupdate", 2, 120.0, media="ptok-old.t2")
    assert heard() == []
    tab.post("timeupdate", 2, 185.0, media="ptok-old.t2")
    assert heard() == [("spent", "t2")]
    _lands(output, item)
    assert heard() == [("listen", "t2", 185)]


def test_a_pause_while_a_start_waits_drops_it_and_stands_on_what_played(output, heard):
    tab, item = _waiting(output)
    tab.post("timeupdate", 2, 47.0)
    tab.post("paused", 2, 48.0)                      # the tab's own, before the route's word
    assert output.b.pause()
    assert output.said() == ("paused", 2, 48.0)
    assert [(d["cmd"], d.get("id")) for d in tab.told] == [("pause", None), ("waits", 0)]
    tab.take()
    _lands(output, item)
    assert tab.words() == [] and output.said() == ("paused", 2, 48.0)
    assert output.b.play() and tab.take() == [("play",)]
    assert heard() == []


def test_a_stop_while_a_start_waits_drops_it(output, heard):
    tab, item = _waiting(output)
    assert output.b.stop() and output.said()[0] == "stopped"
    _lands(output, item)
    assert tab.take() == [("stop",)] and heard() == [("listen", "t2", 40)]


def test_a_pause_of_a_wait_with_nothing_playing_leaves_play_to_start_it(output):
    """Play then sent "play" to an element that held nothing: the tab holds
    the slot's address from the tap."""
    item = _coming(output, 3)
    tab = Tab(output).attach()
    tab.take()
    assert output.b.select(3) and output.b.pause()
    assert output.said() == ("paused", 3, 0.0)
    assert tab.take() == [("load", 3, True, 0.0), ("pause",)]
    _lands(output, item)
    assert tab.words() == [] and output.said() == ("paused", 3, 0.0)
    assert output.b.play() and output.said() == ("loading", 3, 0.0)
    assert tab.take() == [("play",)]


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
    assert tab.told == [{"cmd": "waits", "id": 0}]                  # its list runs again
    tab.post("timeupdate", 2, 51.0)
    assert output.said() == ("playing", 2, 51.0) and heard() == []


def test_a_last_slot_whose_stream_fails_over_silence_is_stopped(output):
    item = _coming(output, 6)
    tab = Tab(output).attach()
    assert output.b.select(6)
    _fails(output, item)
    assert tab.post("failed", 6, 0.0, media="qt6") is None          # its request came to nothing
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
    assert answer["waits"] and "directive" not in answer
    assert heard() == [("listen", "t2", 199)]
    tab.post("timeupdate", 3, 120.0)
    assert output.mgr.latest_status["track_index"] == 5
    item.play = {"kind": "proxy", "token": "tok", "lane": True}
    output.b.slot_ready(5, item)
    answer = tab.post("ended", 3, 200.0)["directive"]
    assert (answer["cmd"], answer["queue_index"], answer["play"], answer["epoch"]) == ("load", 5, True, output.b._epoch)
    assert output.said() == ("playing", 5, 0.0) and heard() == [("listen", "t3", 120)]
    tab.attach(event="timeupdate", slot=5, at=1.0, epoch=output.b._epoch, media="ptok.t5")
    assert [cmd for cmd, *_ in tab.take()] == ["queue"]         # once


def test_a_tab_that_reconnects_under_a_wait_keeps_both(output, heard):
    tab, item = _waiting(output)
    tab.drop()
    tab.attach(event="timeupdate", slot=2, at=60.0, epoch=output.b._epoch, media="f2")
    assert output.said() == ("loading", 3, 0.0) and tab.told[-1]["cmd"] == "waits" and tab.told[-1]["id"]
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
    assert output.said()[:2] == ("loading", 2)
    assert tab.told[-1]["cmd"] == "queue" and tab.told[-1]["queue"][0]["media"] == "f2"     # from the track it holds
    tab.post("timeupdate", 1, 55.0, media="f2")      # the tab found its track under its new number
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
    tab.post("timeupdate", 3, 1.0, media="ptok.t3")
    assert output.said() == ("playing", 3, 1.0) and heard() == []


# -- the review's cases: the newest word stands, and it is of the track it names ----

def test_a_play_whose_tab_has_a_broken_stream_loads_it_again(output):
    """The tab's own Play could not revive its element, was kept while the
    channel was down, and "play" was then sent to an element that errors."""
    tab, holds = _restarted(output)
    assert output.b.play()
    tab.attach(event="error", **holds)
    assert [d for d in tab.take() if d[0] != "queue"] == [("load", 2, True, 42.0)]
    assert output.said() == ("playing", 2, 42.0)


@pytest.mark.parametrize("new_queue", [False, True])
def test_a_play_after_a_tap_that_waits_for_the_channel_is_of_that_start(output, new_queue):
    """A tap on another track, then Play, with no tab on the channel: taken
    for a bare Play, the tab went on with the track the person had left."""
    tab = _playing(output)
    tab.drop()
    if new_queue:
        with output.mgr.queue.mutation():
            output.mgr.queue.replace([_file(11), _file(12)])
        output.b.queue_changed("replace", play=True)
    else:
        assert output.b.select(4)
    assert output.b.play()
    tab.attach(event="timeupdate", slot=2, at=60.0, epoch=output.b._epoch)
    assert tab.take() == [("load", 1 if new_queue else 4, True, 0.0)]


@pytest.mark.parametrize("media", ["f2", "ptok-2.t2"])
def test_a_tab_whose_track_left_the_queue_is_not_taken_by_its_number(output, media):
    """Paused on slot 2, out of hearing, and slot 2 removed: the number
    names the next track now, which the page then showed over the old one."""
    if media != "f2":
        output.items[1].play = {"kind": "proxy", "token": "tok-2", "lane": True}
    tab = _playing(output, media=media)
    tab.post("paused", 2, 41.0, media=media)
    tab.drop()
    output.b._grace_expired()
    assert output.mgr.remove(2)
    tab.attach(event="paused", slot=2, at=41.0, epoch=output.b._epoch, media=media)
    (load,) = [d for d in tab.told if d["cmd"] == "load"]
    assert (load["queue_index"], load["media"], load["play"]) == (2, "f3", False)


def test_a_restarted_node_takes_its_streams_by_their_track(output):
    """A stream goes by another token in each process, and names its track: for
    the claim and for what the tab goes on to by itself."""
    tab, holds = _restarted(output, media="pold-2.t2")
    tab.attach(event="timeupdate", **holds)
    assert output.said() == ("playing", 2, 42.0)
    tab.post("advanced", 3, 0.0, media="pold-3.t3")
    assert output.said() == ("playing", 3, 0.0)


@pytest.mark.parametrize("ready", [False, True])
def test_a_pause_of_a_play_kept_for_the_channel_leaves_no_spinner(output, ready):
    item = output.items[0]
    item.play = {"kind": "pending"}
    assert output.b.play() and output.said()[0] == "loading"
    assert output.b.pause() and output.said() == ("paused", 1, 0.0)
    if ready:
        _lands(output, item)
        assert output.said() == ("paused", 1, 0.0)


def test_a_play_kept_for_the_tab_survives_its_streams_landing(output):
    """Another page's Play while a paused tab was still to reconnect: the
    node, restarted, stood on slot 1, and its stream's landing made of the
    Play a start of the queue from the top."""
    first = output.items[0]
    tab, holds = _restarted(output, media="pold-2.t2")
    first.play = {"kind": "pending"}
    assert output.b.play()
    _lands(output, first)
    tab.attach(event="paused", **holds)
    assert tab.words() == [("play",)] and output.b._index == 2


def test_the_tabs_own_newer_word_ends_the_one_kept_for_it(output):
    """The channel down, its events still heard: a Play from another page,
    then a Pause in the tab. The kept Play started the music after it."""
    tab = _playing(output)
    tab.post("paused", 2, 41.0)
    tab.drop()
    assert output.b.play()
    tab.post("playing", 2, 41.0, said="play")
    tab.post("paused", 2, 44.0, said="pause")
    assert output.said() == ("paused", 2, 44.0)
    tab.attach(event="paused", slot=2, at=44.0, epoch=output.b._epoch, said="pause")
    assert [cmd for cmd, *_ in tab.take()] == ["queue"]
    tab.drop()
    assert output.b.pause()                                       # and the other way round
    tab.post("playing", 2, 44.0, said="play")
    tab.attach(event="timeupdate", slot=2, at=45.0, epoch=output.b._epoch)
    assert [cmd for cmd, *_ in tab.take()] == ["queue"] and output.said()[0] == "playing"


@pytest.mark.parametrize("event, said", [("paused", "pause"), ("playing", "play")])
def test_the_tabs_own_word_answers_a_play_kept_for_it(output, event, said):
    tab = _playing(output)
    tab.post("paused", 2, 41.0)
    tab.drop()
    assert output.b.play()
    tab.post(event, 2, 42.0, said=said)
    tab.attach(event="paused" if said == "pause" else "timeupdate", slot=2, at=42.0, epoch=output.b._epoch)
    assert [cmd for cmd, *_ in tab.take()] == ["queue"]


def test_a_stall_in_the_tab_is_no_word_of_the_persons(output):
    """`playing` comes after every rebuffering too: a Pause kept from another
    page stands over it."""
    tab = _playing(output)
    tab.drop()
    assert output.b.pause()
    assert tab.post("playing", 2, 45.0) == _PAUSE and output.said()[0] == "paused"


def test_a_seek_kept_for_a_track_is_not_of_the_next(output):
    tab = _playing(output)
    tab.drop()
    assert output.b.seek(90)
    tab.post("advanced", 3, 0.0)
    tab.attach(event="timeupdate", slot=3, at=2.0, epoch=output.b._epoch)
    assert [cmd for cmd, *_ in tab.take()] == ["queue"]


def test_a_stop_kept_for_the_channel_is_not_followed_by_the_next_track(output):
    tab = _playing(output)
    tab.drop()
    assert output.b.stop()
    assert tab.post("ended", 2, 200.0) == _STOP
    assert output.said()[0] == "stopped"


def test_a_pause_in_the_tab_drops_the_start_that_waits(output, heard):
    """The tab's Pause is one word, told by its event: the route's is not sent
    beside it."""
    tab, item = _waiting(output)
    tab.post("paused", 2, 48.0, said="pause")
    assert output.said() == ("paused", 2, 48.0)
    _lands(output, item)
    assert tab.told[0] == {"cmd": "waits", "id": 0} and tab.words() == [("waits",)]


@pytest.mark.parametrize("newer", [False, True])
def test_a_pause_the_node_did_not_hear_drops_the_start_it_was_made_under(output, newer):
    """Paused under a start with the link down. The claim names the start the
    tab knew of: that one goes, one tapped elsewhere since does not."""
    item = _coming(output, 3)
    tab = _playing(output)
    assert output.b.select(3)
    known = tab.told[-1]["id"]
    tab.drop()
    if newer:
        assert output.b.select(5)
    tab.take()
    tab.attach(event="paused", slot=2, at=50.0, epoch=output.b._epoch, said="pause", waits=known)
    if newer:
        assert tab.take() == [("load", 5, True, 0.0)]
    else:
        _lands(output, item)
        assert output.said() == ("paused", 2, 50.0) and not [d for d in tab.told if d["cmd"] == "load"]


def test_a_paused_wait_whose_old_track_is_over_lets_the_tab_go_of_it(output):
    """The old track had ended and stayed in the element: Play, under the slot
    the page showed, played it again."""
    tab, item = _waiting(output)
    assert tab.post("ended", 2, 200.0)["directive"]["queue_index"] == 3
    assert output.b.pause() and output.said() == ("paused", 3, 0.0)
    _lands(output, item)
    assert tab.words() == [("pause",)]
    assert output.b.play() and tab.take() == [("play",)]


def test_a_track_of_the_list_before_is_not_counted_as_the_queues(output, heard):
    """The channel dead and a new album played elsewhere: the phone's next
    track is of the queue before. Its number named a track nobody heard."""
    tab = _playing(output)
    tab.drop()
    with output.mgr.queue.mutation():
        output.mgr.queue.replace([_file(n) for n in (21, 22, 23)])
    output.b.queue_changed("replace", play=True)
    tab.post("timeupdate", 2, 199.0)
    tab.post("advanced", 3, 0.0)
    tab.post("timeupdate", 3, 150.0)
    assert heard() == [("listen", "t2", 199)]


def test_an_advance_that_lands_late_moves_nothing_and_has_its_list(output):
    tab = _playing(output)
    tab.post("paused", 3, 4.0, seq=9)
    assert "queue" in tab.post("advanced", 3, 0.0, seq=8)
    assert output.said() == ("paused", 3, 4.0)


def test_a_page_loaded_again_is_heard(output):
    """A page counts its events from its own load."""
    tab = _playing(output)
    tab.post("paused", 2, 41.0, seq=900)
    again = Tab(output)
    again.attach()
    again.post("playing", 2, 41.0)
    assert again.seq == 1 and output.said() == ("playing", 2, 41.0)
    again.post("timeupdate", 2, 60.0)
    assert output.said() == ("playing", 2, 60.0)


def test_another_tab_that_takes_the_output_ends_what_the_old_one_sounded(output, heard):
    tab, item = _waiting(output)
    other = Tab(output, "tab-2").attach()
    assert ("released",) in tab.take()
    assert output.said() == ("loading", 3, 0.0) and heard() == [("listen", "t2", 40)]
    _lands(output, item)
    assert other.take() == [("load", 3, True, 0.0)]


def test_a_start_and_a_tab_that_attaches_meet_once(output, monkeypatch):
    """The channel opens on the event loop while a route parks its start."""
    b = output.b
    tab, real = Tab(output), output.mgr.queue.item_at
    calls = []

    def attaching(index):
        if not calls:
            calls.append(1)
            tab.attach()
        return real(index)
    monkeypatch.setattr(output.mgr.queue, "item_at", attaching)
    assert b._start_at(4, play=True)
    assert [d for d in tab.take() if d[0] == "load"][-1] == ("load", 4, True, 0.0)
    assert b._pending_play_index is None and output.said()[0] == "playing"


def test_a_tab_closed_under_a_wait_sounds_nothing_more(output, heard):
    """Its listen is held, for all the node knows it plays on, until the start
    that waited goes."""
    tab, item = _waiting(output)
    tab.drop()
    output.b._grace_expired()
    assert output.said()[0] == "stopped" and heard() == []
    _lands(output, item)
    fresh = Tab(output, "tab-2").attach()
    assert fresh.take() == [("load", 3, True, 0.0)] and heard() == [("listen", "t2", 40)]


def test_the_window_keeps_the_bytes_of_what_plays_out(output, monkeypatch):
    """The media proxy's budget counts from the slot shown: what still sounds
    behind it is named to it."""
    windows = []
    monkeypatch.setattr(output.mgr, "_maintain_preview_window", lambda idx, start=None: windows.append((idx, start)))
    _waiting(output, slot=6)
    assert windows[-1] == (6, 2)


def test_play_of_a_slot_the_tab_holds_again_goes_on_in_it(output):
    """The paused track gone over a slot whose stream was still coming;
    then a page primed with it. Play from another page is a plain "play"."""
    item = _coming(output, 3)
    tab = _playing(output)
    tab.post("paused", 2, 41.0)
    _taken_out_as_it_begins(output, 2)
    _lands(output, item)
    page = Tab(output, "tab-2").attach()
    assert ("load", 2, False, 0.0) in page.take()
    page.post("playing", 2, 0.0, media="ptok-t3.t3")
    page.post("paused", 2, 3.0, media="ptok-t3.t3")
    assert output.b.play() and page.take() == [("play",)]


def test_a_stream_of_the_queue_before_is_not_taken_by_its_number(output):
    """A number stands for no stream."""
    output.items[1].play = {"kind": "proxy", "token": "tok-2", "lane": True}
    tab = _playing(output, media="ptok-2.t2")
    tab.drop()
    with output.mgr.queue.mutation():
        output.mgr.queue.replace([_file(n) for n in (21, 22, 23)])
    output.b.queue_changed("replace", play=False)
    tab.attach(event="timeupdate", slot=2, at=60.0, epoch=output.b._epoch, media="ptok-2.t2")
    assert [d["media"] for d in tab.told if d["cmd"] == "load"] == ["f22"]
    assert tab.words()[0] == ("stop",)                  # it lets go of what it held: the load is of another epoch
    assert output.said()[0] == "stopped"


# -- a slot whose stream is still to come, reached with nothing sounding (B-557) ---

def _ends_into(output, slot=3, at=199.0):
    """Slot 2 plays to its end and the tab goes on by its own list, to `slot`,
    whose stream is on its way."""
    item = _coming(output, slot)
    tab = Tab(output).attach()
    assert output.b.select(2)
    (load,) = [d for d in tab.told if d["cmd"] == "load"]
    tab.post("playing", 2, 1.0)
    tab.post("timeupdate", 2, at)
    after = load["queue"][1]
    assert (after["queue_index"], after["url"], after.get("coming")) == (slot, f"/m/queued/t{slot}", True)
    tab.take()
    return tab, item, after["media"]


def test_an_album_goes_on_when_the_next_stream_is_late(output, heard):
    """The tab was sent a load with no address and the album ended there; in
    a mixed queue its list left the slot out and the track was walked past.
    The slot is in the list by an address that waits for its stream: the page
    shows the wait, the music goes on as it lands with no word on the channel,
    and the listen begins with the sound."""
    tab, item, media = _ends_into(output)
    answer = tab.post("advanced", 3, 0.0, media=media)
    assert output.said() == ("loading", 3, 0.0) and heard() == [("listen", "t2", 199)]
    assert [e["queue_index"] for e in answer["queue"]] == [3, 4, 5, 6] and not answer["waits"]
    _lands(output, item)
    assert tab.words() == [] and output.said() == ("loading", 3, 0.0) and heard() == []
    tab.post("playing", 3, 0.0, media=media)
    tab.post("timeupdate", 3, 5.0, media=media)
    assert output.said() == ("playing", 3, 5.0) and heard() == []
    tab.post("advanced", 4, 0.0)
    assert output.said() == ("playing", 4, 0.0) and heard() == [("listen", "t3", 5)]


def test_the_answer_to_a_list_run_dry_is_the_address_of_the_stream_to_come(output, heard):
    """A slot the tab's list did not have — a refill added since, its channel
    dead: `ended` is answered with it, landed or not."""
    tab = _playing(output, slot=6)
    late = _file(7)
    late.play, late.provider = {"kind": "pending"}, "demo"
    tab.drop()
    output.mgr.queue.append([late])
    load = tab.post("ended", 6, 200.0)["directive"]
    assert (load["cmd"], load["queue_index"], load["url"], load["play"]) == ("load", 7, "/m/queued/t7", True)
    assert output.said() == ("loading", 7, 0.0) and heard() == [("listen", "t6", 40)]
    tab.post("playing", 7, 0.0, media=load["media"])
    assert output.said() == ("playing", 7, 0.0)


def test_a_stream_that_fails_under_the_wait_walks_on_in_the_answer(output, heard):
    tab, item, media = _ends_into(output)
    _coming(output, 4)
    output.items[4].play = {"kind": "hqp", "path": "/x.flac"}
    tab.post("advanced", 3, 0.0, media=media)
    _fails(output, item)
    assert tab.words() == []
    load = tab.post("failed", 3, 0.0, media=media)["directive"]
    assert (load["queue_index"], load["coming"]) == (4, True) and output.said() == ("loading", 4, 0.0)
    _fails(output, output.items[3])
    load = tab.post("failed", 4, 0.0, media=load["media"])["directive"]
    assert (load["queue_index"], load["media"]) == (6, "f6")         # past the gap after it, too
    assert output.said() == ("playing", 6, 0.0) and heard() == [("listen", "t2", 199)]


@pytest.mark.parametrize("code, words", [
    ("not_found", "Doesn't stream here — no streaming source has it"),
    ("heard", "Heard in full — it streams once")])
def test_a_last_stream_that_fails_under_the_wait_ends_the_queue_with_its_reason(output, heard, code, words):
    tab = _playing(output, slot=5)
    item = _coming(output, 6)
    load = tab.post("ended", 5, 200.0)["directive"]
    _fails(output, item, code)
    assert tab.post("failed", 6, 0.0, media=load["media"]) is None
    assert output.said()[0] == "stopped" and output.mgr.latest_status["error"] == words
    assert heard() == [("listen", "t5", 40)]


@pytest.fixture
def setting(monkeypatch):
    """output.stream_quality in the database, which may refuse the read
    (`busy`), as nothing in this process has read it yet."""
    import routers.settings as settings_router
    from playback import base
    db = SimpleNamespace(value=None, busy=None)

    def read(key):
        if db.busy is not None:
            raise db.busy
        return db.value if key == "output.stream_quality" else None
    monkeypatch.setattr(settings_router, "_read", read)
    monkeypatch.setattr(base, "_stream_quality", "lossless")
    return db


BUSY = PoolError("connection pool exhausted")


def test_the_quality_is_the_owners_as_last_read_where_the_database_does_not_answer(setting, caplog):
    from playback.base import stream_quality
    caplog.set_level("WARNING", logger="playback.base")
    setting.busy = BUSY
    assert stream_quality() == "lossless"               # never read: the setting's own default
    setting.busy = None
    for value, heard in (("opus_96", "opus_96"), ("opus_192", "opus_192"), (None, "lossless"), ("opus_96", "opus_96")):
        setting.value = value
        assert stream_quality() == heard                # a change is heard by the next track
    setting.busy = psycopg2.OperationalError("the database went away")
    assert stream_quality() == "opus_96"
    assert [bool(r.exc_info) for r in caplog.records] == [False, False]
    setting.busy = RuntimeError("a fault of ours")
    with pytest.raises(RuntimeError):
        stream_quality()


@pytest.mark.parametrize("event", ["ended", "advanced"])
def test_a_tab_is_answered_where_the_database_refuses_the_quality(output, setting, monkeypatch, event):
    """The tab does not ask twice: with no answer to the end of its list it
    stood silent, and with none to an advance it kept a list run dry."""
    monkeypatch.setattr(media_urls, "signed_media_url", lambda kind, ident, q=None: f"/m/{kind}/{ident}?{q}")
    setting.value = "opus_96"
    tab = Tab(output).attach()
    assert output.b.select(1)
    tab.post("playing", 1, 1.0)
    setting.busy = BUSY
    answer = tab.post(event, 1 if event == "ended" else 2, LENGTH if event == "ended" else 0.0)
    if event == "ended":
        assert (answer["directive"]["queue_index"], answer["directive"]["url"]) == (2, "/m/file/2?opus_96")
        answer = answer["directive"]
    assert [d["url"] for d in answer["queue"]] == [f"/m/file/{n}?opus_96" for n in range(2, 7)]


def test_an_edit_of_the_queue_reaches_the_tab_where_the_database_refuses_the_quality(output, setting):
    tab = Tab(output).attach()
    assert output.b.select(1)
    tab.post("playing", 1, 1.0)
    tab.take()
    setting.busy = BUSY
    assert output.mgr.remove(3)
    assert [d["url"] for d in tab.told[-1]["queue"]] == ["/m/file/1", "/m/file/2", "/m/file/4", "/m/file/5", "/m/file/6"]


def test_an_end_before_slots_that_do_not_open_passes_them(output):
    """The tab was sent a load with no address for a slot that never plays
    here."""
    tab = _playing(output, slot=2)
    for n in (3, 4):
        output.items[n - 1].play = {"kind": "unplayable", "reason": "off", "code": "off", "lane": True}
    assert tab.post("ended", 2, 200.0)["directive"]["queue_index"] == 5


def test_a_request_that_broke_off_is_made_again_while_the_stream_is_still_to_come(output):
    """A browser that gives an unanswered request up, or a network gone for a
    moment: the wait goes on at the same address, from the second asked."""
    tab, item, media = _ends_into(output)
    tab.post("advanced", 3, 0.0, media=media)
    assert output.b.seek(30) and output.said() == ("loading", 3, 30.0) and tab.take() == [("seek", 30)]
    load = tab.post("failed", 3, 30.0, media=media)["directive"]
    assert (load["queue_index"], load["url"], load["position"]) == (3, "/m/queued/t3", 30.0)
    assert output.said() == ("loading", 3, 30.0)
    _lands(output, item)
    load = tab.post("failed", 3, 30.0, media=media)["directive"]
    assert (load["url"], load["position"]) == ("/m/preview/tok-t3", 30.0)


@pytest.mark.parametrize("by", ["tab", "page"])
def test_a_pause_under_the_wait_drops_it(output, heard, by):
    tab, item, media = _ends_into(output)
    tab.post("advanced", 3, 0.0, media=media)
    tab.take()
    if by == "page":
        assert output.b.pause() and tab.take() == [("pause",)]
    tab.post("paused", 3, 0.0, media=media, said="pause" if by == "tab" else None)
    assert output.said() == ("paused", 3, 0.0)
    _lands(output, item)
    assert tab.words() == [] and output.said() == ("paused", 3, 0.0)
    assert output.b.play() and tab.take() == [("play",)] and output.said() == ("loading", 3, 0.0)
    assert heard() == [("listen", "t2", 199)]


def test_a_stop_under_the_wait_drops_it(output, heard):
    tab, item, media = _ends_into(output)
    tab.post("advanced", 3, 0.0, media=media)
    tab.take()
    assert output.b.stop() and output.said()[0] == "stopped"
    _lands(output, item)
    assert tab.words() == [("stop",)] and output.said()[0] == "stopped"
    assert heard() == [("listen", "t2", 199)]


def test_an_edit_under_the_wait_moves_it_or_starts_what_took_its_place(output):
    tab, item, media = _ends_into(output)
    tab.post("advanced", 3, 0.0, media=media)
    assert output.mgr.remove(1)
    assert output.said()[:2] == ("loading", 2)
    assert (tab.told[-1]["at"], tab.told[-1]["holds"]) == (2, media)
    tab.take()
    _taken_out_as_it_begins(output, 2)
    assert tab.words() == [("load", 2, True, 0.0)] and output.said() == ("playing", 2, 0.0)


def test_the_tab_that_waits_is_gone_and_the_next_one_waits_in_its_place(output):
    tab, item, media = _ends_into(output)
    tab.post("advanced", 3, 0.0, media=media)
    page = Tab(output, "tab-2").attach()
    (load,) = [d for d in page.told if d["cmd"] == "load"]
    assert (load["queue_index"], load["url"], load["play"]) == (3, "/m/queued/t3", True)
    assert output.said() == ("loading", 3, 0.0)


def test_a_phone_whose_channel_is_gone_waits_and_goes_on(output, heard):
    """Nothing reaches it but the answers to its own requests; the grace over,
    the node said `stopped` — and the failure is walked past all the same."""
    tab, item, media = _ends_into(output)
    tab.drop()
    tab.post("advanced", 3, 0.0, media=media)
    output.b._grace_expired()
    _fails(output, item)
    load = tab.post("failed", 3, 0.0, media=media)["directive"]
    assert (load["queue_index"], load["media"]) == (4, "f4")
    tab.post("playing", 4, 0.0)
    assert output.said() == ("playing", 4, 0.0) and heard() == [("listen", "t2", 199)]


def test_a_tab_back_under_the_wait_says_so_and_nothing_restarts(output):
    tab, item, media = _ends_into(output)
    tab.post("advanced", 3, 0.0, media=media)
    tab.drop()
    output.b._grace_expired()
    tab.attach(event="loading", slot=3, at=0.0, epoch=output.b._epoch, media=media)
    assert output.said() == ("loading", 3, 0.0) and tab.words() == []
    tab.drop()                                                      # and one whose request broke meanwhile
    _lands(output, item)
    tab.attach(event="failed", slot=3, at=0.0, epoch=output.b._epoch, media=media)
    assert tab.words() == [("load", 3, True, 0.0)] and output.said() == ("playing", 3, 0.0)


def _in_a_pocket(output):
    """A phone waits for slot 3's stream and its channel is dead, with no word
    of that to the node: what it is told there is lost."""
    tab, item, media = _ends_into(output)
    tab.post("advanced", 3, 0.0, media=media)
    tab.take()
    tab.hears = False
    return tab, item, media


@pytest.mark.parametrize("known", [False, True], ids=["", "the node knows"])
def test_a_pause_a_phone_did_not_hear_holds_what_it_waits_for(output, heard, known):
    """Another page's Pause: the phone's request, the one thing of it the node
    holds, was answered as the stream landed all the same, and it played."""
    tab, item, media = _in_a_pocket(output)
    if known:
        tab.drop()
    held = []

    def paused_and_played():
        assert output.b.pause()
        _lands(output, item)
        held.append(len(output.b._held_requests))
        assert output.said() == ("paused", 3, 0.0)
        assert output.b.play()
    assert _asks(output, "t3", paused_and_played) == (False, "/m/preview/tok-t3") and held == [1]


@pytest.mark.parametrize("word", ["pause", "stop"])
def test_a_word_a_waiting_phone_did_not_hear_is_said_again_as_its_channel_opens(output, word):
    tab, item, media = _in_a_pocket(output)
    assert getattr(output.b, word)()
    tab.take()
    _lands(output, item)

    def back():
        tab.attach(claims=False, event="loading", slot=3, at=0.0, epoch=output.b._epoch, media=media)
        assert tab.words() == [(word,)]
        if word == "pause":
            assert output.said() == ("paused", 3, 0.0)
            tab.post("paused", 3, 0.0, media=media)     # it has it now: the bytes may come
    if word == "pause":
        assert _asks(output, "t3", back) == (False, "/m/preview/tok-t3")
        assert output.said() == ("paused", 3, 0.0)
    else:
        back()
        assert output.said()[0] == "stopped"


@pytest.mark.parametrize("word", ["pause", "stop"])
@pytest.mark.parametrize("known", [False, True], ids=["", "the node knows"])
def test_a_request_that_fails_under_a_pause_or_a_stop_starts_nothing(output, heard, word, known):
    tab, item, media = _in_a_pocket(output)
    if known:
        tab.drop()
    assert getattr(output.b, word)()
    _fails(output, item)
    assert tab.post("failed", 3, 0.0, media=media) == {"directive": {"cmd": word}}
    assert output.said()[0] in ("paused", "stopped") and heard() == [("listen", "t2", 199)]
    assert output.b.play()
    if known:
        tab.attach(event="failed", slot=3, at=0.0, epoch=output.b._epoch, media=media)
    assert ("load", 4, True, 0.0) in tab.words() and output.said() == ("playing", 4, 0.0)


def test_a_stop_a_phone_did_not_hear_ends_its_request(output):
    tab, item, media = _in_a_pocket(output)
    assert _asks(output, "t3", output.b.stop) == (False, None)
    assert tab.post("failed", 3, 0.0, media=media) == _STOP and output.said()[0] == "stopped"


@pytest.mark.parametrize("known", [False, True], ids=["", "the node knows"])
def test_a_start_a_waiting_phone_did_not_hear_reaches_it_by_its_request(output, known):
    tab, item, media = _in_a_pocket(output)
    epoch = output.b._epoch
    if known:
        tab.drop()
    assert _asks(output, "t3", lambda: output.b.select(5)) == (False, None)
    load = tab.post("failed", 3, 0.0, media=media, epoch=epoch)["directive"]
    assert (load["queue_index"], load["play"], load["epoch"]) == (5, True, output.b._epoch)


@pytest.mark.parametrize("paused", [False, True])
def test_a_request_of_a_tab_that_lost_the_output_ends(output, paused):
    """Both would have played as the stream landed."""
    tab, item, media = _in_a_pocket(output)
    if paused:
        tab.post("paused", 3, 0.0, media=media, said="pause")
    page = Tab(output, "tab-2")
    assert _asks(output, "t3", page.attach) == (False, None)
    assert page.words() == ([] if paused else [("load", 3, True, 0.0)])


def test_an_end_that_meets_a_pause_starts_nothing_over_it(output):
    """Another page's Pause and the track's own end, in one round trip."""
    tab = _playing(output)
    tab.hears = False
    assert output.b.pause()
    assert tab.post("ended", 2, 200.0) is None and output.said()[0] == "stopped"


def test_a_load_the_tab_never_heard_is_told_again_where_its_own_list_ends(output):
    """A phone's channel dies with no word to the node: the start another page
    asked for went into it, and the phone's own end, of the epoch before, was
    answered with nothing — silence, the page showing it play."""
    tab = _playing(output)
    before = output.b._epoch
    assert output.b.select(5)
    tab.take()                                                      # it never arrived
    load = tab.post("ended", 2, 200.0, epoch=before)["directive"]
    assert (load["queue_index"], load["play"], load["epoch"]) == (5, True, output.b._epoch)
    assert output.b.pause()
    late = tab.post("ended", 2, 200.0, epoch=before)["directive"]       # that load, which the tab knows by its epoch
    assert (load["epoch"], late["play"]) == (late["epoch"], False)


# Two threads at one moment: `act` runs inside the start that `item`'s address is read for

def _meanwhile(output, monkeypatch, item, act):
    real, calls = BrowserBackend._address.__func__, []

    def read(cls, it, q=None):
        address = real(cls, it, q)
        if it is item and not calls:
            calls.append(1)
            act()
        return address
    monkeypatch.setattr(BrowserBackend, "_address", classmethod(read))


def test_a_stream_that_lands_as_its_start_is_made_is_not_missed(output, monkeypatch):
    """The lane's word came between the look at the slot and the wait on it:
    the page said `loading` until the old track ended."""
    item = _coming(output, 3)
    tab = _playing(output)
    _meanwhile(output, monkeypatch, item, lambda: _lands(output, item))
    assert output.b.select(3)
    assert tab.words()[-1] == ("load", 3, True, 0.0) and output.said() == ("playing", 3, 0.0)


def test_the_old_tracks_end_and_the_landing_make_one_start(output, monkeypatch):
    tab, item = _waiting(output)
    answers = []
    _meanwhile(output, monkeypatch, item, lambda: answers.append(tab.post("ended", 2, 200.0)))
    _lands(output, item)
    (load,) = [a["directive"] for a in answers if a] + [d for d in tab.told if d["cmd"] == "load"]
    assert load["queue_index"] == 3 and load["epoch"] == output.b._epoch


def test_a_tap_that_meets_a_tracks_end_stands_and_is_told_to_the_tab(output, monkeypatch):
    """The end's own start was decided before the tap: it goes no more."""
    tab = _playing(output)
    before = output.b._epoch
    _meanwhile(output, monkeypatch, output.items[2], lambda: output.b.select(5))
    load = tab.post("ended", 2, 200.0)["directive"]
    assert (load["queue_index"], load["epoch"]) == (5, before + 1) and output.b._epoch == before + 1
    assert output.said() == ("playing", 5, 0.0)


def test_a_tap_right_after_a_tracks_end_is_heard_is_the_answer(output, monkeypatch):
    tab = _playing(output)
    real = BrowserBackend._hear

    def then_tapped(self, *args, **kw):
        heard = real(self, *args, **kw)
        monkeypatch.setattr(BrowserBackend, "_hear", real)
        return heard and self.select(5)
    monkeypatch.setattr(BrowserBackend, "_hear", then_tapped)
    before = output.b._epoch
    load = tab.post("ended", 2, 200.0)["directive"]
    assert (load["queue_index"], load["epoch"], output.b._epoch) == (5, before + 1, before + 1)
    assert output.said() == ("playing", 5, 0.0)


def test_a_last_stream_that_fails_as_another_slot_is_tapped_ends_nothing(output, monkeypatch):
    tab, item = _waiting(output, slot=6)
    real = BrowserBackend._unplayable_reason

    def reason(self, first, skipped):
        if self._index == 6:
            self.select(4)
        return real(self, first, skipped)
    monkeypatch.setattr(BrowserBackend, "_unplayable_reason", reason)
    _fails(output, item)
    assert tab.words() == [("load", 4, True, 0.0)] and output.said() == ("playing", 4, 0.0)
    assert "error" not in output.mgr.latest_status


def test_a_tap_over_a_wait_for_another_stream_is_waited_for_by_the_tab(output, heard):
    """Paused in its own wait, the tab sounds nothing: no start waits over it."""
    tab, item, media = _ends_into(output)
    _coming(output, 5)
    tab.post("advanced", 3, 0.0, media=media)
    tab.post("paused", 3, 0.0, media=media, said="pause")
    tab.take()
    assert output.b.select(5)
    assert tab.take() == [("load", 5, True, 0.0)] and output.said() == ("loading", 5, 0.0)
    assert heard() == [("listen", "t2", 199)]


def test_a_spot_an_output_switch_carried_is_held_through_the_tabs_wait(output):
    _coming(output, 3)
    tab = Tab(output).attach()
    output.b.resume_at(3, 21.0)
    assert output.b.play_on() and output.said() == ("loading", 3, 21.0)
    tab.drop()
    output.b._grace_expired()
    assert output.mgr.latest_status["resume"] == {"index": 3, "position": 21.0}


def test_a_landing_further_on_is_told_in_the_tabs_list(output):
    """The tab fetches ahead what its list names: it was told of a stream that
    landed only as the slot before it began."""
    item = _coming(output, 4)
    tab = _playing(output)
    _lands(output, item)
    (told,) = tab.told
    assert [(e["media"], e.get("coming")) for e in told["queue"]][2] == ("ptok-t4.t4", None)


# -- an edit of the queue after a restart under a streamed album (B-557) --------

@pytest.mark.parametrize("landed", [False, True], ids=["still to come", "landed"])
@pytest.mark.parametrize("event", ["timeupdate", "paused"])
def test_an_edit_after_a_restart_leaves_the_track_that_sounds_alone(output, heard, landed, event):
    """The node back from a restart knows its streams by other tokens, or none
    yet: the track the tab plays was found nowhere in the queue, and any edit
    started it over from 0:00."""
    tab, holds = _restarted(output, media="pold-2.t2")
    for n in range(1, 7):
        _coming(output, n)
    if landed:
        output.items[1].play = {"kind": "proxy", "token": "new-2", "lane": True}
    tab.attach(event=event, **holds)
    state = "playing" if event == "timeupdate" else "paused"
    assert output.said() == (state, 2, 42.0)
    tab.take(), heard()
    assert output.mgr.append([_file(7)])
    assert output.mgr.remove(5)
    assert tab.words() == [] and output.said() == (state, 2, 42.0)
    assert output.mgr.remove(1)                                     # one before it: only its number moves
    assert (tab.told[-1]["cmd"], tab.told[-1]["at"], tab.told[-1]["holds"]) == ("queue", 1, "pold-2.t2")
    assert tab.words() == [] and output.said() == (state, 1, 42.0)
    tab.post(event, 1, 50.0, media="pold-2.t2", epoch=holds["epoch"])
    assert output.said() == (state, 1, 50.0) and heard() == []


def test_an_edit_before_the_tab_is_back_from_the_restart_moves_its_track_too(output):
    """The tab's number is of the queue before the edit; the track that stream
    is of says where it stands now."""
    tab, holds = _restarted(output, media="pold-2.t2")
    for n in range(1, 7):
        _coming(output, n)
    assert output.mgr.remove(1)
    tab.attach(event="paused", **holds)
    assert output.said() == ("paused", 1, 42.0) and tab.words() == []


def test_the_tabs_list_after_a_restart_is_of_this_nodes_addresses(output):
    """The tab's own was of streams the process before had: past what it held
    of them, the next track's address opened nothing and the album ended."""
    tab, holds = _restarted(output, media="pold-2.t2")
    for n in range(1, 7):
        _coming(output, n)
    tab.attach(event="timeupdate", **holds)
    (told,) = [d for d in tab.told if d["cmd"] == "queue"]
    assert [e["url"] for e in told["queue"]][:2] == ["/m/queued/t2", "/m/queued/t3"]
    assert (told["at"], told["holds"]) == (2, "pold-2.t2")
    tab.post("advanced", 3, 0.0, media="qt3", epoch=holds["epoch"])
    assert output.said() == ("loading", 3, 0.0)


# -- a tab that comes back to an output another tab holds (B-557) --------------

@pytest.mark.parametrize("pocket", [False, True], ids=["", "its channel dead"])
@pytest.mark.parametrize("restart", [True, False], ids=["restart", "drop"])
def test_a_tab_that_comes_back_stops_nothing_that_plays_on_another(output, heard, restart, pocket):
    """A paused tab posts nothing, so it sat out up to 30 s of its channel's
    backoff; a Play on another page meanwhile made that page the renderer, and
    the tab's return took the output back: the music stopped."""
    tab, holds = _restarted(output) if restart else (_playing(output), None)
    if not restart:
        tab.post("paused", 2, 42.0)
        tab.drop()
        holds = {"slot": 2, "at": 42.0, "epoch": output.b._epoch, "media": "f2"}
    page = Tab(output, "tab-2").attach()
    assert output.b.select(3)
    page.post("playing", 3, 1.0)
    page.take(), tab.take(), heard()
    if pocket:                                                  # only its own requests reach the node
        page.drop()
        output.b._grace_expired()
        page.post("timeupdate", 3, 20.0)
        heard()
    tab.attach(claims=False, event="paused", **holds)
    assert tab.take() == [("released",)]
    tab.drop()                                                  # its stream ends with that word
    page.post("timeupdate", 3, 30.0)
    assert page.take() == [] and output.said() == ("playing", 3, 30.0) and heard() == []
    if pocket:
        page.attach(claims=False, event="timeupdate", slot=3, at=31.0, epoch=output.b._epoch)
        assert page.words() == [] and output.said() == ("playing", 3, 31.0)
    assert output.b.pause() and page.take() == [("pause",)] and output.b.renderer_attached
    tab.attach()                                                # a person picks it: it takes the output
    assert page.take() == [("released",)] and output.b._tab == "tab-1"


def test_a_tab_that_comes_back_to_an_output_nobody_holds_has_it(output):
    tab, holds = _restarted(output)
    tab.attach(claims=False, event="timeupdate", **holds)
    assert tab.words() == [] and output.said() == ("playing", 2, 42.0)
    tab.attach(claims=False, event="timeupdate", **{**holds, "at": 43.0})      # and its own reconnect
    assert tab.words() == [] and output.said() == ("playing", 2, 43.0)


def test_of_two_tabs_back_after_a_restart_the_one_that_sounds_has_the_output(output):
    """A laptop asleep as the output went elsewhere was never told so. Back
    first, it held the output, and the phone that played was released."""
    tab, holds = _restarted(output)
    laptop = Tab(output, "laptop").attach(claims=False, event="paused", slot=5, at=9.0, epoch=3)
    assert output.said() == ("paused", 5, 9.0)
    laptop.take()
    tab.attach(claims=False, event="timeupdate", **holds)
    assert laptop.take() == [("released",)]
    assert tab.words() == [] and output.said() == ("playing", 2, 42.0)
    laptop.attach(claims=False, event="timeupdate", slot=5, at=9.0, epoch=3)     # and none from one that plays
    assert laptop.take() == [("released",)] and output.said() == ("playing", 2, 42.0)


def test_once_a_person_has_started_something_here_no_tab_that_comes_back_takes_it(output):
    tab, holds = _restarted(output)
    page = Tab(output, "tab-2").attach(claims=False)
    assert output.b.select(4)
    page.post("paused", 4, 3.0)
    tab.attach(claims=False, event="timeupdate", **holds)
    assert tab.take() == [("released",)] and output.said() == ("paused", 4, 3.0)


# -- one play is one listen, whatever the channel does (B-599) -----------------

@pytest.fixture
def listens(output, monkeypatch):
    """What is written of the listens and what each service is told, at the
    seams the real tracker goes through: a row's (track, second, completed,
    skipped), a service's track. `rows()` waits for the writer."""
    import types

    import listenbrainz_auth
    import listenbrainz_submit
    from playback import sessions, tracker
    monkeypatch.undo()          # the output fixture's own stubs of the tracker, laid again below
    monkeypatch.setattr(media_urls, "signed_media_url", lambda kind, ident, q=None: f"/m/{kind}/{ident}")
    import routers.settings as settings_router
    monkeypatch.setattr(settings_router, "_read", lambda key: None)
    from playback import browser_backend
    monkeypatch.setattr(browser_backend, "_DISCONNECT_GRACE_S", 60.0)
    monkeypatch.setattr(output.mgr, "_schedule_persist", lambda: None)
    monkeypatch.setattr(output.mgr.lane, "maintain", lambda: None)
    for name, value in (("_first_play_said", True), ("_play_session", None), ("_carried", False),
                        ("_last_heard", None), ("_sounding", False)):
        monkeypatch.setattr(tracker, name, value)
    said = types.SimpleNamespace(written=[], lastfm=[], listenbrainz=[], closed=[])
    monkeypatch.setattr(tracker, "_write_listen", said.written.append)
    monkeypatch.setattr(tracker, "_lastfm_report", lambda method, *, track_id, **k: (
        said.lastfm.append(track_id) if method == "scrobble" else None) or True)
    monkeypatch.setattr(listenbrainz_auth, "held", lambda: True)
    monkeypatch.setattr(listenbrainz_submit, "playing_now", lambda **k: None)
    monkeypatch.setattr(listenbrainz_submit, "queue",
                        lambda *, track_id, **k: said.listenbrainz.append(track_id) or True)
    monkeypatch.setattr(sessions, "close_active_session", lambda queue, items: said.closed.append(len(items)))

    def rows():
        assert tracker.written(10)
        return [(w["tid"], round(w["dur"]), w["comp"], w["skip"]) for w in said.written]
    said.rows = rows
    return said


def _hears(tab, slot, start, end):
    for at in range(start, end + 1, 10):
        tab.post("timeupdate", slot, float(at))


def _cut(output, at, slot=2) -> Tab:
    """A tab that played `slot` to `at` and is out of hearing since."""
    tab = Tab(output).attach()
    assert output.b.select(slot)
    tab.post("playing", slot, 0.0)
    _hears(tab, slot, 10, at)
    tab.drop()
    output.b._grace_expired()
    assert output.said() == ("stopped", slot, float(at))
    assert output.mgr.latest_status["resume"] == {"index": slot, "position": float(at)}
    tab.take()
    return tab


@pytest.mark.parametrize("by", ["its event", "its channel"])
@pytest.mark.parametrize("at", [70, 130], ids=["before the scrobble", "after it"])
def test_a_tab_heard_again_goes_on_with_its_listen(output, listens, at, by):
    """The channel of a phone in a pocket drops while the music goes on. Its
    listen was ended five seconds later and another opened as it was heard
    again, past the scrobble's half at once: two rows and two scrobbles."""
    tab = _cut(output, at)
    assert listens.rows() == []
    if by == "its channel":
        tab.attach(claims=False, event="timeupdate", slot=2, at=at + 20.0, epoch=output.b._epoch)
        assert tab.words() == []
    _hears(tab, 2, at + 20, 190)
    tab.post("advanced", 3, 0.0)
    assert listens.rows() == [("t2", 190, True, False)]
    assert listens.lastfm == listens.listenbrainz == ["t2"]


def test_a_tab_heard_by_its_events_alone_is_never_out_of_hearing(output, listens):
    """Its channel dead, its requests go through: each puts the grace off."""
    tab = _playing(output, at=60.0)
    tab.drop()
    first = output.b._grace_timer
    tab.post("timeupdate", 2, 61.0)
    assert first.finished.is_set() and output.b._grace_timer.is_alive()
    output.b._grace_expired()                           # and once they stop, it is
    assert output.said() == ("stopped", 2, 61.0) and listens.rows() == []


@pytest.mark.parametrize("at", [70, 130])
def test_the_last_track_ends_in_a_tab_out_of_hearing(output, listens, at):
    """The queue's last slot: the listening session is closed by its end, once,
    never by the cut; the listen counts to where the tab says it ended."""
    tab = _cut(output, at, slot=6)
    assert listens.closed == []
    assert tab.post("ended", 6, 200.0) is None
    assert listens.rows() == [("t6", 200, True, False)] and listens.closed == [6]
    assert listens.lastfm == listens.listenbrainz == ["t6"]
    assert output.said()[0] == "stopped" and "resume" not in output.mgr.latest_status


@pytest.mark.parametrize("where", ["in the tab", "on another page"])
def test_a_pause_during_the_cut_ends_nothing(output, listens, where):
    tab = _cut(output, 70)
    if where == "in the tab":
        tab.attach(claims=False, event="paused", slot=2, at=150.0, epoch=output.b._epoch, said="pause")
        assert output.said() == ("paused", 2, 150.0)
    else:
        assert output.b.pause() and output.said() == ("stopped", 2, 70.0)
        tab.attach(claims=False, event="timeupdate", slot=2, at=150.0, epoch=output.b._epoch)
        assert tab.words() == [("pause",)] and output.said() == ("paused", 2, 150.0)
        tab.post("paused", 2, 150.0)
        assert output.b.play()
    assert listens.rows() == []
    if where == "in the tab":
        assert listens.lastfm == ["t2"]                 # it was heard to there
    _hears(tab, 2, 160, 190)
    tab.post("advanced", 3, 0.0)
    assert listens.rows() == [("t2", 190, True, False)]
    assert listens.lastfm == listens.listenbrainz == ["t2"]


@pytest.mark.parametrize("word", [None, "pause", "select"])
def test_what_the_tab_came_to_is_told_before_the_words_kept_for_it(output, listens, word):
    """A Pause of another page's, or another track's start, was carried out on
    the tab's return first: the seconds it had played on to were lost, and the
    scrobble with them."""
    tab = _cut(output, 70)
    if word is not None:
        assert getattr(output.b, word)(*([5] if word == "select" else []))
    tab.attach(claims=False, event="timeupdate", slot=2, at=150.0, epoch=output.b._epoch)
    output.b.select(4)
    assert listens.rows()[0] == ("t2", 150, True, False) and listens.lastfm == ["t2"]


def test_a_paused_tab_that_comes_back_played_nothing(output, listens, clock):
    """Its channel drops overnight: no second of it, no later end, no play
    on any page."""
    import datetime as dt
    tab = _playing(output, at=0.0)
    _hears(tab, 2, 10, 70)
    tab.post("paused", 2, 70.0)
    heard = clock.at
    said, tell = [], output.mgr._push_status
    output.monkeypatch.setattr(output.mgr, "_push_status", lambda data: said.append(data["state"]) or tell(data))
    for _ in range(2):
        tab.drop()
        output.b._grace_expired()
        clock.at += dt.timedelta(hours=5)
        tab.attach(claims=False, event="paused", slot=2, at=70.0, epoch=output.b._epoch)
    assert "paused" in said and "playing" not in said
    assert output.b.select(4)
    assert listens.rows() == [("t2", 70, False, False)] and listens.written[0]["end"] == heard


def test_a_tab_that_stands_at_the_queues_end_is_no_listen(output, listens):
    """Its element rests, paused, at the end of the last track: each return of
    its channel was the track heard out once more."""
    tab = Tab(output).attach()
    assert output.b.select(6)
    tab.post("playing", 6, 0.0)
    _hears(tab, 6, 10, 190)
    tab.post("ended", 6, 200.0)
    for _ in range(3):
        tab.drop()
        output.b._grace_expired()
        tab.attach(claims=False, event="paused", slot=6, at=200.0, epoch=output.b._epoch)
    assert output.b.select(1)
    assert listens.rows() == [("t6", 190, True, False)]
    assert listens.lastfm == listens.listenbrainz == ["t6"] and listens.closed == [6]


def test_a_tick_in_flight_past_a_stop_opens_no_listen(output, listens):
    """Or one of a phone whose dead channel the node still takes for open."""
    tab = _playing(output, at=0.0)
    _hears(tab, 2, 10, 130)
    tab.hears = False
    assert output.b.stop()
    assert tab.post("timeupdate", 2, 131.0) == _STOP
    assert listens.rows() == [("t2", 130, True, False)] and listens.lastfm == ["t2"]


@pytest.mark.parametrize("held", ["out of hearing", "just dropped", "paused, just dropped"])
@pytest.mark.parametrize("first", ["its channel", "its Play"])
def test_a_second_tab_that_plays_on_goes_on_with_the_listen(output, listens, held, first):
    """Play in another tab takes the output at the second last heard: the same
    play. The tab before it comes back to be let go of, and says no more."""
    if held == "out of hearing":
        tab = _cut(output, 130)
    else:
        tab = _playing(output, at=0.0)
        _hears(tab, 2, 10, 130)
        if held.startswith("paused"):
            tab.post("paused", 2, 130.0)
        tab.drop()
        tab.take()
    page = Tab(output, "tab-2")
    if first == "its channel":
        page.attach()
        assert output.b.play()
    else:
        assert output.b.play() and output.said() == ("stopped", 2, 130.0)
        page.attach()
    assert [d["position"] for d in page.told if d["cmd"] == "load"] == [130.0]
    page.post("playing", 2, 130.0)
    tab.attach(claims=False, event="timeupdate", slot=2, at=160.0, epoch=1)
    assert tab.words() == [("released",)]
    tab.post("timeupdate", 2, 161.0)
    _hears(page, 2, 140, 190)
    page.post("advanced", 3, 0.0)
    assert listens.rows() == [("t2", 190, True, False)]
    assert listens.lastfm == listens.listenbrainz == ["t2"]


@pytest.fixture
def clock(monkeypatch):
    """The tracker's clock, moved by hand."""
    import datetime as dt

    from playback import tracker

    class Clock(dt.datetime):
        at = dt.datetime(2026, 12, 23, 20, 0, tzinfo=dt.timezone.utc)

        @classmethod
        def now(cls, tz=None):
            return cls.at

    monkeypatch.setattr(tracker, "datetime", Clock)
    return Clock


@pytest.mark.parametrize("word", [
    lambda out: out.b.select(4), lambda out: out.b.stop(), lambda out: out.mgr.remove(2),
], ids=["another track", "a Stop", "its track removed"])
def test_a_listen_whose_tab_never_comes_back_ends_where_it_was_last_heard(output, listens, clock, word):
    """At that second and that hour, and no skip: how far it was heard after
    is not known."""
    import datetime as dt
    _cut(output, 70)
    heard, clock.at = clock.at, clock.at + dt.timedelta(hours=14)
    word(output)
    Tab(output, "tab-2").attach()
    assert listens.rows() == [("t2", 70, False, False)]
    assert listens.written[0]["end"] == heard


def test_the_spot_goes_with_its_track(output, listens):
    """Removed while the tab was out of hearing: Play starts what took its
    place from its top, not at the second the track before stood at."""
    _cut(output, 70)
    assert output.mgr.remove(2)
    assert output.said() == ("stopped", 2, 0.0) and "resume" not in output.mgr.latest_status
    assert output.b.play()
    assert Tab(output, "tab-2").attach().words() == [("load", 2, True, 0.0)]


def test_a_stop_a_playing_phone_did_not_hear_reaches_it_in_an_answer(output, listens):
    """Another page's Stop ends the listen; the phone plays on until its next
    event is answered. Taken as playing, it was a second listen."""
    tab = _cut(output, 130)
    assert output.b.stop()
    assert tab.post("timeupdate", 2, 140.0) == _STOP
    assert output.said() == ("stopped", 2, 0.0)
    assert listens.rows() == [("t2", 130, True, False)] and listens.lastfm == ["t2"]
    tab.post("playing", 2, 0.0, said="play")                        # its own Play since is newer
    assert output.said() == ("playing", 2, 0.0)


@pytest.mark.parametrize("channel", ["dead, the node does not know", "dropped", "out of hearing"])
def test_a_pause_a_playing_phone_did_not_hear_reaches_it_in_an_answer(output, listens, channel):
    """Another page's Pause was told on the channel alone: a phone in a pocket,
    whose channel is dead, played on, and the page read "playing" a second
    after the press."""
    tab = _playing(output, at=0.0)
    _hears(tab, 2, 10, 70)
    tab.hears = False
    if channel != "dead, the node does not know":
        tab.drop()
    if channel == "out of hearing":
        output.b._grace_expired()
    assert output.b.pause()
    before = output.said()
    assert before == ("stopped" if channel == "out of hearing" else "paused", 2, 70.0)
    assert tab.post("timeupdate", 2, 80.0) == _PAUSE
    assert output.said() == before
    assert tab.post("paused", 2, 80.6) is None                      # it has taken it
    assert output.said() == ("paused", 2, 80.6)
    assert tab.post("playing", 2, 80.6, said="play") is None        # its own Play since is newer
    _hears(tab, 2, 90, 190)
    tab.post("advanced", 3, 0.0)
    assert output.said() == ("playing", 3, 0.0)
    assert listens.rows() == [("t2", 190, True, False)] and listens.lastfm == ["t2"]


def test_a_pause_a_phone_did_not_hear_holds_past_its_tracks_end(output):
    """The track ends before the next event is answered: the phone goes on by
    its own list, or its list is over."""
    tab = _playing(output)
    tab.drop()
    assert output.b.pause()
    assert tab.post("advanced", 3, 0.0) == _PAUSE
    tab.post("paused", 3, 0.4)
    assert output.said() == ("paused", 3, 0.4)
    assert tab.post("playing", 3, 0.4, said="play") is None
    output.b._grace_expired()
    assert output.b.pause()
    assert tab.post("ended", 3, 200.0) is None and output.said()[0] == "stopped"


def test_a_pause_as_a_phone_goes_on_to_a_stream_to_come_leaves_play_waiting(output):
    item = _coming(output, 3)
    tab = _playing(output)
    tab.drop()
    assert output.b.pause()
    media = f"q{item.track_id}"
    assert tab.post("advanced", 3, 0.0, media=media) == _PAUSE
    tab.post("paused", 3, 0.0, media=media)
    assert output.said() == ("paused", 3, 0.0)
    tab.attach(claims=False, event="paused", slot=3, at=0.0, epoch=output.b._epoch, media=media)
    assert output.b.play() and output.said() == ("loading", 3, 0.0)


def test_a_pause_under_a_start_kept_for_the_channel_is_of_the_track_that_sounds(output):
    tab = _playing(output)
    tab.drop()
    assert output.b.select(5) and output.b.pause()
    assert output.said()[:2] == ("paused", 2)
    assert tab.post("timeupdate", 2, 41.0) == _PAUSE


def test_a_pause_a_phone_did_not_hear_outlives_the_removal_of_its_track(output):
    """What took the track's place is given to the tab paused, and the channel
    brings it no more than the Pause did: the answer brings both."""
    tab = _playing(output)
    tab.hears = False
    before = output.b._epoch
    assert output.b.pause()
    _taken_out_as_it_begins(output, 2)
    assert output.said() == ("paused", 2, 0.0)
    held = tab.post("timeupdate", 2, 41.0, epoch=before)["directive"]
    assert (held["cmd"], held["queue_index"], held["media"], held["play"]) == ("load", 2, "f3", False)
    assert tab.post("playing", 2, 0.0, media="f3", said="play") is None and output.said() == ("playing", 2, 0.0)


@pytest.mark.parametrize("word", ["pause", "stop"])
def test_a_word_a_playing_phone_did_not_hear_is_said_again_as_its_channel_opens(output, word):
    """The channel was dead and nobody knew: the first the node hears of the
    phone is the channel it opens."""
    tab = _playing(output)
    tab.hears = False
    assert getattr(output.b, word)()
    tab.take()
    tab.attach(claims=False, event="timeupdate", slot=2, at=60.0, epoch=output.b._epoch)
    assert tab.words() == [(word,)]
    assert output.said() == (("paused", 2, 60.0) if word == "pause" else ("stopped", 2, 0.0))


@pytest.mark.parametrize("word", ["pause", "stop"])
def test_a_word_said_as_a_tick_is_heard_stands(output, monkeypatch, word):
    """Two requests at one moment: the tick passed the look for the word and
    then said "playing" over it. After a Stop nothing of the tab's corrects it."""
    tab, held = _playing(output), output.b._held
    tab.hears = False

    def said_meanwhile(*a):
        monkeypatch.setattr(output.b, "_held", held)
        assert getattr(output.b, word)()
        return held(*a)
    monkeypatch.setattr(output.b, "_held", said_meanwhile)
    assert tab.post("timeupdate", 2, 41.0) == {"directive": {"cmd": word}}
    assert output.said()[0] == {"pause": "paused", "stop": "stopped"}[word]


def test_a_play_since_is_newer_than_a_pause_a_phone_did_not_hear(output):
    tab = _playing(output)
    tab.hears = False
    assert output.b.pause() and output.b.play()
    assert tab.post("timeupdate", 2, 41.0) == _PLAY and output.said() == ("playing", 2, 41.0)
    assert tab.post("timeupdate", 2, 42.0) is None


def test_a_pause_after_a_stop_leaves_the_stop_to_be_heard(output):
    tab = _playing(output)
    tab.hears = False
    assert output.b.stop() and output.b.pause()
    assert tab.post("timeupdate", 2, 41.0) == _STOP
    assert output.said() == ("stopped", 2, 0.0)


# -- another page's Play, Pause and Stop, each with its number (OUTPUT-LOWS-1) ---

def _paused_in_an_answer(output, known=False) -> Tab:
    """A phone in a pocket, its channel dead, which took another page's Pause
    from the answer to its tick; `known`: the node knows the channel is down."""
    tab = _playing(output)
    tab.hears = False
    if known:
        tab.drop()
    assert output.b.pause() and tab.post("timeupdate", 2, 41.0) == _PAUSE
    return tab


@pytest.mark.parametrize("word, answer", [("pause", _PAUSE), ("stop", _STOP)])
def test_a_tick_that_comes_amid_the_press_is_past_it(output, monkeypatch, word, answer):
    """The word is owed before the state is said: a phone out of hearing had the
    node play on, and the page with it, by the tick between the two."""
    tab = _playing(output)
    tab.hears = False
    emit, told = output.b._emit_now, []

    def ticks():
        monkeypatch.setattr(output.b, "_emit_now", emit)
        told.append(tab.post("timeupdate", 2, 41.0))
        emit()
    monkeypatch.setattr(output.b, "_emit_now", ticks)
    assert getattr(output.b, word)()
    assert told == [answer] and output.said()[0] == {"pause": "paused", "stop": "stopped"}[word]


@pytest.mark.parametrize("known", [False, True], ids=["", "the node knows"])
def test_a_play_after_a_pause_a_phone_took_reaches_it(output, known):
    """Told on the dead channel alone, it was lost for good: the phone stayed
    silent past its channel's return, the page saying "paused"."""
    tab = _paused_in_an_answer(output, known)
    assert output.b.play()                                          # as the phone's `paused` is on its way
    assert tab.post("paused", 2, 41.1) == _PLAY
    assert tab.post("playing", 2, 41.1) is None and output.said() == ("playing", 2, 41.1)
    assert output.b.pause()
    assert tab.post("timeupdate", 2, 42.0) == _PAUSE and tab.post("paused", 2, 42.1) is None
    tab.take()
    assert output.b.play()                                          # nothing more is heard of it until its channel opens
    tab.attach(claims=False, event="paused", slot=2, at=42.1, epoch=output.b._epoch)
    assert tab.words()[-1] == ("play",)
    tab.post("playing", 2, 42.1)
    tab.attach(claims=False, event="timeupdate", slot=2, at=43.0, epoch=output.b._epoch)
    assert tab.words() == [] and output.said() == ("playing", 2, 43.0)


def test_a_second_pause_stands_for_nothing_once_the_phone_has_it(output):
    """A paused element fires no `pause`: the second stood on, and the first
    event of the person's next Play that did not carry it was answered with a
    Pause."""
    tab = _playing(output)
    assert output.b.pause()
    tab.post("paused", 2, 41.0)
    assert output.b.pause()
    assert tab.post("timeupdate", 2, 42.0) is None and output.said() == ("playing", 2, 42.0)


def test_a_pause_taken_from_an_answer_is_not_told_again_as_the_channel_opens(output):
    """It was kept for the channel beside: it fell on the person's own Play in
    the phone, whose request was lost."""
    tab = _paused_in_an_answer(output, known=True)
    tab.post("paused", 2, 41.1)
    tab.attach(claims=False, event="timeupdate", slot=2, at=43.0, epoch=output.b._epoch)
    assert tab.words() == [] and output.said() == ("playing", 2, 43.0)


def test_the_answer_to_the_persons_own_press_ends_the_words_it_is_newer_than(output):
    """A slow channel brings them later: the tab is told how far they go."""
    tab = _playing(output)
    tab.hears = False
    for said, event, other in (("play", "playing", output.b.pause), ("pause", "paused", output.b.play)):
        assert other()
        n = tab.told[-1]["n"]
        assert output.b.on_client_event(tab.name, took=tab.took, **tab._state(
            event, 2, 41.0, output.b._epoch, said=said)) == {"n": n}


@pytest.mark.parametrize("channel", ["dead, the node does not know", "dropped"])
def test_a_play_over_a_stop_a_phone_did_not_hear_is_a_start(output, channel):
    """Of the track from its top: the phone, which would take the Stop first,
    holds nothing a bare Play goes on with."""
    tab = _playing(output)
    tab.hears = False
    if channel == "dropped":
        tab.drop()
    assert output.b.stop() and output.b.play()
    load = tab.post("ended" if channel != "dropped" else "timeupdate", 2, 60.0,
                    epoch=None if channel == "dropped" else output.b._epoch - 1)["directive"]
    assert (load["cmd"], load["queue_index"], load["play"], load["position"]) == ("load", 2, True, 0.0)
    assert load["epoch"] == output.b._epoch and output.said() == ("playing", 2, 0.0)


def test_a_play_over_a_stream_that_broke_starts_it_again(output):
    """An element in error plays nothing by a Play: the track is loaded anew,
    from the second it broke at."""
    tab = _playing(output)
    tab.hears = False
    assert output.b.pause() and output.b.play()
    load = tab.post("error", 2, 60.0)["directive"]
    assert (load["cmd"], load["queue_index"], load["play"], load["position"]) == ("load", 2, True, 60.0)


def test_nothing_a_tab_says_from_before_a_stop_is_heard_after_it(output):
    """Its Pause and another page's Stop crossed: the node read "paused" over a
    tab that held nothing, and each Play told it was a bare one (the reader's
    finding 7)."""
    tab = _playing(output)
    paused = tab._state("paused", 2, 41.0, output.b._epoch, said="pause")
    took = tab.took
    assert output.b.stop()
    output.b.on_client_event(tab.name, took=took, **paused)
    assert output.said() == ("stopped", 2, 0.0)
    assert output.b.play() and tab.words()[-1] == ("load", 2, True, 0.0)


@pytest.mark.parametrize("then, play", [((), False), (("play",), True)], ids=["", "then a Play"])
def test_a_word_over_a_start_a_phone_did_not_hear_brings_the_start(output, then, play):
    """A tap on track 5 and a Pause, both told on a dead channel: paused where
    it was, the phone went on with track 2 at the next Play."""
    tab = _playing(output)
    tab.hears = False
    before = output.b._epoch
    assert output.b.select(5) and output.b.pause()
    for word in then:
        assert getattr(output.b, word)()
    load = tab.post("timeupdate", 2, 41.0, epoch=before)["directive"]
    assert (load["queue_index"], load["play"], load["epoch"]) == (5, play, output.b._epoch)
    if not play:
        assert output.b.play()                                      # paused there, it says nothing until its channel opens
        tab.take()
        tab.attach(claims=False, event="paused", slot=5, at=0.0, epoch=output.b._epoch)
        assert tab.words() == [("play",)]
        assert tab.post("playing", 5, 0.0) is None and output.said() == ("playing", 5, 0.0)


def test_a_play_over_a_start_a_phone_did_not_hear_begins_it_as_its_channel_opens(output):
    tab = _playing(output)
    tab.hears = False
    before = output.b._epoch
    assert output.b.select(5) and output.b.pause() and output.b.play()
    tab.take()
    tab.attach(claims=False, event="paused", slot=2, at=41.0, epoch=before)
    assert tab.words() == [("stop",), ("load", 5, True, 0.0)] and output.said() == ("playing", 5, 0.0)


def test_a_page_from_before_the_numbers_takes_a_word_by_the_answer_that_brings_it(output):
    """The node updated under a phone in a pocket: its page is the old one until
    it is seen again, and says no number."""
    tab = _playing(output)

    def post(event, at, **more):
        return output.b.on_client_event(tab.name, **tab._state(event, 2, at, output.b._epoch, **more))
    for word, event in (("pause", "paused"), ("play", "playing")):
        assert getattr(output.b, word)()
        assert post("timeupdate", 42.0)["directive"]["cmd"] == word
        assert post(event, 42.1) is None and output.said() == (event, 2, 42.1)
    assert output.b.stop()
    assert post("timeupdate", 43.0)["directive"]["cmd"] == "stop" and output.said()[0] == "stopped"


def test_a_words_number_grows_past_the_tabs_own_whatever_the_clock(output, monkeypatch):
    """The node restarts and its clock has stepped back: told under a number the
    tab had come to, a Pause was passed over for as long as the step."""
    import playback.browser_backend as browser_backend
    tab, holds = _restarted(output)
    tab.took = 9 * 10 ** 12
    monkeypatch.setattr(browser_backend, "new_id", lambda: 1)
    assert output.b.pause()                                         # said before the tab is back: not one it has come to
    tab.attach(claims=False, event="timeupdate", **holds)
    assert tab.told[-1] == {"cmd": "pause", "n": 9 * 10 ** 12 + 1}
    assert output.b.play() and tab.told[-1] == {"cmd": "play", "n": 9 * 10 ** 12 + 2}


# -- a start told on a channel that was dead (OUTPUT-LOWS-1) ---------------------

def _tapped(output, slot=5) -> tuple:
    """A tap on `slot` on another page, told to a phone in a pocket on a dead
    channel: the phone, and the epoch it still plays in."""
    tab = _playing(output)
    tab.hears = False
    before = output.b._epoch
    assert output.b.select(slot)
    tab.take()
    return tab, before


def _started(answer) -> tuple:
    load = answer["directive"]
    return load["cmd"], load["queue_index"], load["play"], load["position"]


def test_a_tap_a_phone_did_not_hear_reaches_it_at_its_next_tick(output):
    """It played the track before to its end, every page showing the other."""
    tab, before = _tapped(output)
    assert _started(tab.post("timeupdate", 2, 41.0, epoch=before)) == ("load", 5, True, 0.0)
    assert tab.post("playing", 5, 0.0) is None and output.said() == ("playing", 5, 0.0)


def test_a_landed_start_a_phone_did_not_hear_reaches_it_at_its_next_tick(output):
    """The start waited for its stream while the track before played on."""
    item = _coming(output, 5)
    tab, before = _tapped(output)
    assert tab.post("timeupdate", 2, 41.0) is None and output.said()[:2] == ("loading", 5)
    _lands(output, item)
    assert _started(tab.post("timeupdate", 2, 42.0, epoch=before)) == ("load", 5, True, 0.0)


def test_the_persons_play_over_a_start_the_phone_did_not_hear_is_of_that_start(output):
    """Paused since on the page that tapped it. (Their Pause there is the tab's
    to hold: test_browser_output_js, start_twice.)"""
    tab, before = _tapped(output)
    assert output.b.pause()
    assert _started(tab.post("playing", 2, 41.0, epoch=before, said="play")) == ("load", 5, True, 0.0)
    assert tab.post("playing", 5, 0.0) is None and output.said() == ("playing", 5, 0.0)


@pytest.mark.parametrize("held", ["playing", "paused", "paused in the tab", "stopped"])
def test_a_start_a_phone_did_not_hear_begins_as_its_channel_opens(output, held):
    """It was primed there, paused, as a page loaded anew is."""
    tab, before = _tapped(output)
    if held == "stopped":
        assert output.b.stop() and tab.post("timeupdate", 2, 41.0, epoch=before) == _STOP and output.b.play()
        tab.take()
        tab.attach(claims=False)
    else:
        tab.attach(claims=False, event="timeupdate" if held == "playing" else "paused", slot=2, at=60.0, epoch=before,
                   said="pause" if held == "paused in the tab" else None)
    play = held != "paused in the tab"
    assert tab.words()[-1] == ("load", 5, play, 0.0) and output.said()[:2] == ("playing" if play else "paused", 5)


def test_a_page_loaded_again_is_primed_whatever_started_before(output):
    """It cannot play without a tap: it holds no track, and has come to no word."""
    tab = _playing(output)
    tab.took = 0
    tab.attach(claims=False)
    assert tab.words() == [("load", 2, False, 40.0)] and output.said()[0] == "paused"


def test_a_tab_that_takes_the_output_of_a_playing_one_is_primed(output):
    """It had words of its own to come to, once; what plays was never a start of its."""
    _playing(output)
    other = Tab(output, "t2")
    other.took = 1
    other.attach(claims=True)
    assert other.words()[-1] == ("load", 2, False, 40.0) and output.said()[0] == "paused"


def test_a_start_that_waits_for_a_tab_leaves_the_listen_of_the_one_out_of_hearing(output, listens):
    """The assistant starts another track with no page open: the phone plays on
    what it had, and that is still its one listen."""
    tab = _cut(output, 130)
    assert output.b.select(5)
    tab.post("timeupdate", 2, 150.0)
    tab.attach(claims=False, event="timeupdate", slot=2, at=160.0, epoch=output.b._epoch)
    assert tab.words() == [("load", 5, True, 0.0)] and output.said() == ("playing", 5, 0.0)
    assert listens.rows() == [("t2", 150, True, False)] and listens.lastfm == ["t2"]


def test_the_output_changed_meanwhile_plays_on_the_same_listen(output, listens):
    """The spot is carried as from any output that holds one."""
    from playback import tracker
    from playback.base import PlaybackStatus
    _cut(output, 130)
    spot = output.mgr.spot()
    assert spot == (2, 130.0, False)
    tracker.carry_listen(True)
    other = object.__new__(BrowserBackend)
    output.mgr._active = other
    for state, at in (("stopped", 0.0), ("paused", 130.0), ("playing", 130.0), ("playing", 190.0)):
        output.mgr._on_backend_status(other, PlaybackStatus(
            state=state, position=at, length=LENGTH, queue_index=0 if state == "stopped" else 2))
    output.mgr._on_backend_status(other, PlaybackStatus(state="playing", position=0.0, length=LENGTH, queue_index=3))
    assert listens.rows() == [("t2", 190, True, False)] and listens.lastfm == ["t2"]


# -- the volume after a restart (B-557) ----------------------------------------

def test_a_restarted_node_takes_the_tabs_volume(output):
    """It said 100 whatever the tab played at, and a step down from there was
    a jump up."""
    tab, holds = _restarted(output)
    tab.attach(volume=30, event="timeupdate", **holds)
    assert output.mgr.latest_status["volume"] == 30 and tab.words() == []
    assert output.b.volume_down() and tab.take() == [("volume",)]
    assert output.mgr.latest_status["volume"] == 25


def test_a_volume_said_while_no_tab_was_here_stands_over_the_tabs(output):
    tab, holds = _restarted(output)
    assert output.b.set_volume(60)
    tab.attach(volume=30, event="timeupdate", **holds)
    assert tab.words() == [("volume",)] and output.mgr.latest_status["volume"] == 60


def test_a_page_loaded_again_plays_at_the_volume_set(output):
    tab = _playing(output)
    assert output.b.set_volume(30)
    tab.drop()
    page = Tab(output)
    page.attach(volume=100)
    assert (page.told[0]["cmd"], page.told[0]["level"]) == ("volume", 30)
    assert output.mgr.latest_status["volume"] == 30


# -- the request held at such an address --------------------------------------

def _asks(output, track_id, then=lambda: None):
    """The address the held request comes to; `then` runs while it waits."""
    async def go():
        task = asyncio.create_task(output.b.stream_of(track_id))
        await asyncio.sleep(0.01)
        early = task.done()
        await asyncio.to_thread(then)
        return early, await asyncio.wait_for(task, 5)
    return asyncio.run(go())


def test_the_request_waits_for_the_stream_and_comes_to_it(output):
    item = _coming(output, 3)
    assert _asks(output, "t3", lambda: _lands(output, item)) == (False, "/m/preview/tok-t3")
    assert _asks(output, "t3") == (True, "/m/preview/tok-t3")        # it has landed already
    assert not output.b._held_requests


@pytest.mark.parametrize("ends", [
    lambda output, item: _fails(output, item),
    lambda output, item: output.mgr.remove(3),
    lambda output, item: output.b.queue_changed("replace") if output.mgr.queue.replace([_file(9)]) else None,
    lambda output, item: output.b.shutdown(),
], ids=["fails", "removed", "replaced", "output let go"])
def test_the_request_ends_where_nothing_comes(output, ends):
    item = _coming(output, 3)
    assert _asks(output, "t3", lambda: ends(output, item)) == (False, None)


def test_the_request_follows_its_track_through_an_edit_and_a_file_come_back(output):
    item = _coming(output, 3)

    def moves():
        output.mgr.remove(1)
        item.play = None                        # its folder answers again
        output.b.queue_changed("rebind")
    assert _asks(output, "t3", moves) == (False, "/m/file/3")


def test_the_media_route_holds_the_request_and_sends_it_on(output, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import playback.manager as manager_module
    import routers.media as media
    monkeypatch.setattr(media_urls, "signed_media_url", _SIGNED)
    monkeypatch.setattr(media_urls, "secret", lambda: b"k")
    monkeypatch.setattr(manager_module, "manager", output.mgr)
    app = FastAPI()
    app.include_router(media.router)
    client = TestClient(app, follow_redirects=False)
    item = _coming(output, 3)
    address = output.b._address(item)["url"]
    assert address.startswith("/api/player/media/queued/t3?")
    threading.Timer(0.05, _lands, (output, item)).start()
    answer = client.get(address)
    assert answer.status_code == 307 and answer.headers["location"].startswith("/api/player/media/preview/tok-t3?")
    assert client.get(address.replace("sig=", "sig=0")).status_code == 401
    _fails(output, item)
    assert client.get(address).status_code == 404


def test_a_held_request_ends_with_its_client_and_with_the_server():
    import serving

    class Request:
        def __init__(self):
            self.leaves = asyncio.Event()
            self.messages = [{"type": "http.request"}]

        async def receive(self):
            if self.messages:
                return self.messages.pop()
            await self.leaves.wait()
            return {"type": "http.disconnect"}

    async def go(end):
        request, cancelled = Request(), []

        async def answer():
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.append(1)
                raise
        task = asyncio.create_task(serving.while_asked(request, answer()))
        await asyncio.sleep(0.01)
        end(request)
        return await asyncio.wait_for(task, 5), cancelled

    assert asyncio.run(go(lambda request: request.leaves.set())) == (None, [1])
    assert asyncio.run(go(lambda request: serving._end_streams())) == (None, [1])
    assert not serving._streams

    async def answered():
        async def answer():
            return "it"
        return await serving.while_asked(Request(), answer())
    assert asyncio.run(answered()) == "it"
