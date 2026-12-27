"""Playback status plumbing: the manager hears the ACTIVE backend only, the
DLNA liveness probe is decided by the first address that answers, and a
failure on our own disk is never read as the renderer going away."""

import asyncio
import errno
import socket
import sys
import time
import types
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from playback.base import Capabilities, PlaybackStatus, PlayerBackend, SlotPlays, Sounding, WalkedPast  # noqa: E402
from async_upnp_client.exceptions import (  # noqa: E402
    UpnpConnectionError, UpnpConnectionTimeoutError)
from playback.dlna_backend import DlnaBackend, renderer_online  # noqa: E402
from playback.manager import PlaybackManager  # noqa: E402
from playback.queue import CanonicalQueue, QueueItem  # noqa: E402
from streaming import service as streaming_service  # noqa: E402
from streaming.proxy import MediaProxy  # noqa: E402


class _Stub(PlayerBackend):
    id = "stub"
    label = "stub"

    def start(self): pass
    def shutdown(self): pass
    def capabilities(self): return Capabilities()
    def play(self): return True
    def pause(self): return True
    def stop(self): return True
    def next(self): return True
    def previous(self): return True
    def select(self, index, track_id=None): return True


def test_manager_hears_the_active_backend_only():
    mgr = PlaybackManager()
    live = _Stub(mgr._on_backend_status)
    stale = _Stub(mgr._on_backend_status)
    mgr._active = live

    # The output the user just left fails its switch-away stop: its error
    # tick must not reach the status the new output owns.
    stale._emit(PlaybackStatus(state="stopped",
                               extra={"error": "'stale' stop failed"}))
    assert mgr.latest_status == {"state": "disconnected"}

    live._emit(PlaybackStatus(state="stopped", queue_index=0))
    assert mgr.latest_status["state"] == "stopped"
    assert "error" not in mgr.latest_status
    assert mgr.latest_status["output"]["label"] == "stub"


def test_the_scrobbles_may_go_as_the_listening_pauses_or_stops_never_at_a_track_change(monkeypatch):
    """Leaving the listening — a pause, a Stop, a load that ended stopped —
    lets the Last.fm scrobbles waiting go (lastfm_scrobbles.flush), behind
    the write of the listen it ended; a track change loads between two
    plays and lets nothing go."""
    import lastfm_scrobbles
    from playback import tracker
    monkeypatch.setattr(tracker, "track_play_event", lambda *a, **k: False)
    flushed = []
    monkeypatch.setattr(tracker, "behind_writes", flushed.append)
    mgr = PlaybackManager()
    out = _Stub(mgr._on_backend_status)
    mgr._active = out
    for state, flushes in (("playing", 0), ("loading", 0), ("playing", 0), ("paused", 1), ("playing", 1),
                           ("loading", 1), ("stopped", 2), ("stopped", 2), ("loading", 2), ("stopped", 3)):
        out._emit(PlaybackStatus(state=state))
        assert len(flushed) == flushes, state
    assert set(flushed) == {lastfm_scrobbles.flush}


def test_only_a_slot_of_the_queue_sounding_ends_what_a_play_said_of_its_failures(monkeypatch):
    """A Play none of whose slots streams is said (`stream_event`) until
    something of the queue sounds. What plays at no slot of it is no such
    sound: another controller's entry on the output, a track of the queue
    before that a renderer plays on — each took the word back before."""
    from playback import tracker
    monkeypatch.setattr(tracker, "track_play_event", lambda *a, **k: None)
    mgr = PlaybackManager()
    mgr.lane.maintain = lambda: None
    out = _Stub(mgr._on_backend_status)
    mgr._active = out
    slot = QueueItem(track_id="t-1", media_file_id=None, source={"kind": "track"}, title="One",
                     play={"kind": "unplayable", "reason": "x", "code": "unknown", "lane": True})
    mgr.queue.replace([slot])
    mgr._play_started([slot], slot)
    mgr._slot_failed(slot, 1, "unknown")
    said = mgr.latest_status["stream_event"]
    assert (said["kind"], said["all"]) == ("not_streamable", True)
    for extra in ({"source": "external"}, {"unslotted": True}):
        out._emit(PlaybackStatus(state="playing", position=12.0, length=200.0, queue_index=0,
                                 extra=extra))
        assert mgr.latest_status.get("stream_event") == said, extra
    out._emit(PlaybackStatus(state="playing", position=1.0, length=200.0, queue_index=1))
    assert "stream_event" not in mgr.latest_status


def test_a_play_from_a_slot_is_said_when_its_streams_fail_from_there_on(monkeypatch):
    """A queue played from its third slot (PLAYBACK-UI-1's "from here", a
    Resume): the lane fetches from there on, the slots before it never fail.
    Its first two streams failing — the third's and the fourth's — is said,
    and every one from the start on failing is "all"."""
    from playback import tracker
    monkeypatch.setattr(tracker, "track_play_event", lambda *a, **k: None)
    mgr = PlaybackManager()
    mgr.lane.maintain = lambda: None
    mgr._active = _Stub(mgr._on_backend_status)
    slots = [QueueItem(track_id=f"t-{n}", media_file_id=None, source={"kind": "track"},
                       title=f"T{n}", play={"kind": "pending"}) for n in (1, 2, 3, 4, 5)]
    mgr.queue.replace(slots)
    mgr._play_started(slots, slots[2])
    mgr._slot_failed(slots[2], 3, "region")
    assert "stream_event" not in mgr.latest_status
    mgr._slot_failed(slots[3], 4, "region")
    said = mgr.latest_status["stream_event"]
    assert (said["all"], said["reason"]) == (False, "region")
    mgr._slot_failed(slots[4], 5, "region")
    assert mgr.latest_status["stream_event"]["all"] is True


def test_renderer_online_is_decided_by_the_first_address_that_answers():
    with socket.socket() as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        renderer = {
            # A stale address that swallows the connect (a device that left
            # this network answers nothing) must not hold up the live one.
            "location": "http://10.255.255.1:5500/desc.xml",
            "locations": [f"http://127.0.0.1:{port}/desc.xml"],
        }
        t0 = time.monotonic()
        assert renderer_online(renderer, timeout=2.0)
        assert time.monotonic() - t0 < 1.5
    assert not renderer_online(
        {"location": f"http://127.0.0.1:{port}/desc.xml"}, timeout=0.5)
    assert not renderer_online({}, timeout=0.5)


def test_a_disk_failure_is_not_the_renderer_leaving():
    backend = types.SimpleNamespace(label="KANN_ULTRA", _gone=False, _error=None,
                                    _emit_now=lambda state=None: None)
    backend._lose = lambda: setattr(backend, "_gone", True)
    # The library's drive unmounted under the node: the load cannot read the
    # file. The renderer answered nothing wrong — detaching it and telling
    # the user to wake it sent them after a device that was on.
    for e in (FileNotFoundError(errno.ENOENT, "No such file or directory",
                                "/music/A/B/01.flac"),
              OSError(errno.ENODEV, "No such device")):
        DlnaBackend._cmd_failed(backend, e, "load and play")
        assert backend._gone is False
        assert "did not respond" not in backend._error
    for e in (UpnpConnectionError("refused"), UpnpConnectionTimeoutError("timed out"),
              TimeoutError()):
        backend._gone = False
        DlnaBackend._cmd_failed(backend, e, "load and play")
        assert backend._gone is True


def test_a_library_gone_from_disk_is_walked_past_without_recursing(monkeypatch):
    monkeypatch.setattr(streaming_service, "_proxy",
                        MediaProxy(port=0, advertised_host="127.0.0.1",
                                   file_token_key=b"test-key"))
    monkeypatch.setattr("playback.dlna_backend.stream_quality", lambda: "lossless")
    queue = CanonicalQueue()
    # Every owned slot of an unmounted library is one to skip, and a queue
    # longer than the old per-slot recursion could go (~1000) must end in
    # the reason, not a RecursionError.
    queue.replace([QueueItem(track_id=f"t{i}", media_file_id=i,
                             source={"kind": "file", "path": f"/nonexistent/{i}.flac",
                                     "format": "FLAC"},
                             title=f"T{i}", artist="A")
                   for i in range(1, 1201)])
    statuses = []
    backend = DlnaBackend(emit=lambda b, s: statuses.append(s), queue=queue,
                          renderer={"udn": "uuid:stub", "name": "KANN_ULTRA",
                                    "location": "http://127.0.0.1:9/desc.xml"})
    backend._dmr = types.SimpleNamespace(is_subscribed=True, transport_state=None,
                                         volume_level=None, sink_protocol_info=[])
    assert asyncio.run(backend._load_seq(1, halts=backend._halts, walked=WalkedPast())) is False
    assert backend._error.startswith("1200 queued track(s) could not be read")
    assert backend._gone is False
    assert statuses[-1].state == "stopped"


def test_empty_backend_tags_fall_back_to_the_queue_item():
    mgr = PlaybackManager()
    mgr.queue.replace([QueueItem(
        track_id=None, media_file_id=7,
        source={"kind": "file", "path": "E:/Music/A/01.flac", "format": "FLAC"},
        title="Song", artist="Artist", album="Album")])
    live = _Stub(mgr._on_backend_status)
    mgr._active = live
    # HQPlayer knows an http-served slot only as 'HTTP stream' and reports
    # empty tags for it: the queue item names the track.
    live._emit(PlaybackStatus(state="stopped", queue_index=1,
                              extra={"artist": "", "album": "", "song": ""}))
    st = mgr.latest_status
    assert (st["artist"], st["album"], st["song"]) == ("Artist", "Album", "Song")


def test_a_next_block_takes_its_places_at_once_in_its_order(monkeypatch):
    """A block queued Next (a CUE album, an m4a set, a streamed album) is
    committed whole, in one mutation: right behind the playing slot, in its
    own order — not at the end, and not backwards."""

    def item(n):
        return QueueItem(track_id=f"t{n}", media_file_id=n,
                         source={"kind": "file", "path": f"/m/{n}.flac",
                                 "format": "FLAC"},
                         title=f"T{n}", artist="A")

    mgr = PlaybackManager()
    # The test database is the live one: the queue snapshot stays out of it.
    monkeypatch.setattr(mgr, "_schedule_persist", lambda: None)
    mgr.queue.replace([item(1), item(2)])
    mgr._latest_status = {"state": "playing", "track_index": 1}

    assert mgr.append([item(10), item(11), item(12)], "next") == 3

    assert [it.track_id for it in mgr.queue.snapshot()] == [
        "t1", "t10", "t11", "t12", "t2"]


def test_a_seek_the_output_refused_answers_in_its_words(monkeypatch):
    """The output refused the Seek in its own words: the route answers ok
    false with them, as it does a Pause, so the person is told what it said."""
    import routers.player as player

    class Refusing:
        def seek(self, seconds):
            return False

        def refusal(self):
            return "HQPlayer refused Seek"

        def refused_attempt(self):
            return None

        def pressing(self):
            return None

    monkeypatch.setattr(player, "manager", types.SimpleNamespace(backend=Refusing))
    assert player.seek(player.SeekRequest(position=30)) == {"ok": False, "refusal": "HQPlayer refused Seek"}


def test_the_status_a_connection_opens_with_carries_the_floor_of_its_events(monkeypatch):
    """The page's event stream: the status it opens with carries
    `event_floor`, an id of the events' kind minted at the connection — an
    event with an id at or under it (the one that status carries; one that
    comes back on a later status) happened before the connection, and the
    page tells none of them (`output_event`, ROON-COEX §12.6); an event
    minted after it is above the floor. A status pushed after is a live one,
    with no floor, and the floor is the stream's own, never kept on the
    manager's status."""
    import json

    from routers import player as player_router
    from routers import settings as settings_router
    monkeypatch.setattr(settings_router, "_notices_state", lambda: {})
    monkeypatch.setattr(settings_router, "identity_event", lambda: {"status": None})
    monkeypatch.setattr(settings_router, "_guidance_state", lambda: {"tasks": []})
    monkeypatch.setattr(settings_router, "phantom_places", lambda: {"shown": {}})
    monkeypatch.setattr(settings_router, "terms_state", lambda: {"ask": False})
    from playback.base import new_id
    mgr = player_router.manager
    before = new_id()
    monkeypatch.setattr(mgr, "_latest_status", {"state": "stopped", "output_event": {"id": before, "kind": "took"}})

    async def run():
        stream = (await player_router.events_stream(tab=None)).body_iterator
        assert await stream.__anext__() == 'data: {"t": "hello"}\n\n'
        first = json.loads((await stream.__anext__())[6:])
        assert first["t"] == "status" and first["d"]["output_event"] == {"id": before, "kind": "took"}
        floor = first["d"]["event_floor"]
        assert before < floor < new_id()
        slots = json.loads((await stream.__anext__())[6:])
        assert slots["t"] == "slots" and slots["d"] == {"version": mgr.queue.version, "slots": []}
        assert json.loads((await stream.__anext__())[6:])["t"] == "reach"
        # the Library's words at connect: a wake, the connection's name, what the node is (B-318), the switches of
        # music beyond the library, the network's terms, the key of the owner's files (B-542), the trail
        assert [json.loads((await stream.__anext__())[6:])["d"]["event"] for _ in range(7)] == [
            "wake", "stream", "console", "phantoms", "terms", "owned", "guidance"]
        assert json.loads((await stream.__anext__())[6:])["t"] == "notice"
        assert json.loads((await stream.__anext__())[6:])["t"] == "identity"
        mgr._push_status({"state": "stopped", "output": {}, "output_event": {"id": new_id(), "kind": "refused"}})
        live = json.loads((await asyncio.wait_for(stream.__anext__(), 3))[6:])
        assert live["t"] == "status" and "event_floor" not in live["d"]
        assert live["d"]["output_event"]["id"] > floor and "event_floor" not in mgr.latest_status
        reading = asyncio.ensure_future(stream.__anext__())
        await asyncio.sleep(0.05)
        reading.cancel()
        try:
            await reading
        except (StopAsyncIteration, asyncio.CancelledError):
            pass

    asyncio.run(run())


def test_a_queue_edit_while_stopped_keeps_the_outputs_words_on_the_status(monkeypatch):
    """The manager's own stopped status after a queue edit (an append while
    nothing plays) is about the queue; what the output said last stands on
    it until the backend's next tick — a page ends a toast with the status
    that says its condition no more: without them an append under a
    takeover's spot ended that toast, and a silent HQPlayer's next status
    raised "not answering" again for the person who had closed it
    (ROON-COEX §12.7, review round 1)."""
    mgr = PlaybackManager()
    mgr._active = _Stub(mgr._on_backend_status)
    mgr.queue.replace([QueueItem(track_id="t1", media_file_id=1, source={"kind": "file", "path": "/m/1.flac"},
                                 title="One", artist="A")])
    said = {"diagnosis": {"id": 7, "code": "not_played"}, "output_event": {"id": 9, "kind": "took"},
            "resume": {"index": 1, "position": 47}, "building": {"since": 1.0, "silent": True},
            "not_answering": "HQPlayer is not answering", "rebuilding": True}
    monkeypatch.setattr(mgr, "_latest_status", {"state": "stopped", "process_speed": 1.0, **said})
    mgr._emit_idle_status()
    assert {k: mgr.latest_status.get(k) for k in said} == said
    assert mgr.latest_status["song"] == "One" and mgr.latest_status["process_speed"] == 0.0
    # ...and none of them is made up where the output said none
    monkeypatch.setattr(mgr, "_latest_status", {"state": "stopped"})
    mgr._emit_idle_status()
    assert not set(said) & set(mgr.latest_status)
    # With no output attached the output's other words go — there is none to say them again — but
    # the spot a failed attach held stays through an append, which moves no slot (the next Play
    # starts there); a removal moves the slot it names, and nothing follows to correct it: it goes.
    mgr._active = None
    monkeypatch.setattr(PlaybackManager, "output_info", property(lambda self: {"type": None, "label": None}))
    monkeypatch.setattr(mgr, "_latest_status", {"state": "disconnected", **said})
    mgr._emit_idle_status()
    assert {k for k in said if k in mgr.latest_status} == {"diagnosis", "resume"}
    monkeypatch.setattr(mgr, "_latest_status", {"state": "disconnected", **said})
    mgr._emit_idle_status(slots_moved=True)             # as a removal with no output attached says it
    assert {k for k in said if k in mgr.latest_status} == {"diagnosis"}
    import inspect
    assert "self._emit_idle_status(slots_moved=True)" in inspect.getsource(PlaybackManager.remove)


class _Asked(_Stub):
    """An output that keeps what the queue's removals asked of it."""

    def __init__(self, emit):
        super().__init__(emit)
        self.asked = []

    def queue_remove(self, index):
        self.asked.append(index)
        return True


def _plays(monkeypatch, *ids, slot=2, state="playing"):
    """A queue of the tracks `ids` and an output that says `state` of `slot`."""
    mgr = PlaybackManager()
    monkeypatch.setattr(mgr, "_schedule_persist", lambda: None)
    monkeypatch.setattr(mgr.lane, "maintain", lambda: None)
    mgr.queue.replace([QueueItem(track_id=t, media_file_id=n, title=t, artist="A",
                                 source={"kind": "file", "path": f"/m/{n}.flac", "format": "FLAC"})
                       for n, t in enumerate(ids, 1)])
    b = mgr._active = _Asked(mgr._on_backend_status)
    b._emit(PlaybackStatus(state=state, queue_index=slot, item=mgr.queue.item_at(slot)))
    return mgr, b


@pytest.mark.parametrize("state, goes", [("playing", False), ("paused", False), ("loading", False),
                                         ("unknown", False), ("stopped", True)])
def test_the_slot_that_plays_is_removed_on_no_output(monkeypatch, state, goes):
    """The owner's rule of 2026-12-27, judged once for every output: nothing
    is asked of it. It is the slot, never the track: queued twice, the other
    one goes."""
    mgr, b = _plays(monkeypatch, "t1", "t2", "t3", "t2", state=state)
    if not goes:
        for track_id in ("t2", None):
            with pytest.raises(SlotPlays):
                mgr.remove(2, track_id)
        assert b.asked == [] and len(mgr.queue) == 4
    assert mgr.remove(4, "t2") and mgr.remove(1, "t1")
    assert b.asked == [4, 1] and [it.track_id for it in mgr.queue.snapshot()] == ["t2", "t3"]
    if goes:
        assert mgr.remove(1, "t2")                  # by the item the status named, not its number
        return
    with pytest.raises(SlotPlays):
        mgr.remove(1, "t2")
    monkeypatch.setattr(PlaybackManager, "output_info", property(lambda self: {"type": None, "label": None}))
    mgr._active = None                              # its output let go: nothing plays
    mgr._latest_status = {"state": "disconnected"}
    assert mgr.remove(1, "t2")


def test_the_track_that_sounds_under_a_start_that_waits_is_removed_once_that_one_has_begun(monkeypatch):
    """Slot 3 waits for its stream while track 1 sounds: neither goes. Once
    slot 3 plays, slot 1 is a row like any other."""
    mgr, b = _plays(monkeypatch, "t1", "t2", "t3", slot=1)
    first, waits = mgr.queue.item_at(1), mgr.queue.item_at(3)
    b._emit(PlaybackStatus(state="loading", queue_index=3, item=waits, sounding=Sounding(first, "playing", 9.0, 200.0)))
    for slot in (1, 3):
        with pytest.raises(SlotPlays):
            mgr.remove(slot)
    b._emit(PlaybackStatus(state="playing", queue_index=3, item=waits))
    assert mgr.remove(1, "t1") and b.asked == [1]


def test_the_x_of_a_list_a_moment_old_takes_no_track_that_plays(monkeypatch):
    """Two browsers with one queue. A drew its list as slot 1 played, and its
    × of slot 2 comes as that one plays: 409, and why. B took slot 1 out
    meanwhile: A's × of slot 3 names a track the slot holds no more — 409 as
    ever, another answer — and B's new list has the playing track at slot 1."""
    from fastapi import HTTPException
    from routers import player
    mgr, b = _plays(monkeypatch, "t1", "t2", "t3", "t4", slot=1)
    monkeypatch.setattr(player, "manager", mgr)

    def x(slot, track_id):
        try:
            return player.remove(player.RemoveRequest(index=slot, track_id=track_id))
        except HTTPException as e:
            return e.status_code, e.detail
    plays = (409, {"reason": "playing", "message": "This track is playing. Next skips it."})
    b._emit(PlaybackStatus(state="playing", queue_index=2, item=mgr.queue.item_at(2)))
    assert x(2, "t2") == plays                                                              # A
    assert x(1, "t1") == {"ok": True, "index": 1}                                           # B
    assert x(3, "t3") == (409, "queue changed — refresh and try again")                     # A
    assert x(1, "t2") == plays                                                              # B
    assert x(2, "t3") == {"ok": True, "index": 2}
    assert [it.track_id for it in mgr.queue.snapshot()] == ["t2", "t4"] and b.asked == [1, 2]


def test_the_stopped_status_of_a_queue_that_starts_with_a_stream_names_its_track(monkeypatch):
    """The manager's own stopped status on a queue whose first slot streams
    names the track as a playing stream's status does (`preview_track_id`):
    Now Playing draws a track by its id (B-478, review round 2) — one with
    none was drawn from the status's words, the track before standing."""
    mgr = PlaybackManager()
    mgr._active = _Stub(mgr._on_backend_status)
    first = QueueItem(track_id="t1", media_file_id=None, source={"kind": "track"}, title="One", artist="A",
                      album_id="alb")
    first.play = {"kind": "proxy", "token": "tok1", "lane": True}
    mgr.queue.replace([first])
    monkeypatch.setattr(mgr, "_latest_status", {"state": "stopped"})
    mgr._emit_idle_status()
    st = mgr.latest_status
    assert (st["preview"], st["preview_track_id"], st["album_id"]) == (True, "t1", "alb")


def test_the_spot_a_stopped_output_resumes_is_its_items_slot_on_the_queue_the_status_is_read_with():
    """B-470: an output says the spot its Play resumes as it builds its
    status; an edit that commits before the manager reads the queue moved it
    — the slot is its item's on the queue the status's version names, and
    `at_end` is judged there; an edit that took the item took the spot."""
    from playback.browser_backend import BrowserBackend
    mgr = PlaybackManager()
    mgr.queue.replace([QueueItem(track_id=f"t{i}", media_file_id=i,
                                 source={"kind": "file", "path": f"/m/{i}.flac", "format": "FLAC"},
                                 title=f"T{i}", artist="A") for i in (1, 2, 3)])
    built = []
    b = BrowserBackend(emit=lambda _, st: built.append(st), queue=mgr.queue)
    mgr._active = b
    b.resume_at(2, 30.0)
    said = built[-1]
    assert said.extra["resume"]["item"] is mgr.queue.item_at(2)
    mgr.queue.remove(3)                     # committed between the output's look and the manager's
    mgr.queue.insert_after(1, [QueueItem(track_id="t9", media_file_id=9,
                                         source={"kind": "file", "path": "/m/9.flac", "format": "FLAC"},
                                         title="T9", artist="A")])
    mgr._on_backend_status(b, said)
    st = mgr.latest_status
    assert st["resume"] == {"index": 3, "position": 30.0} and st["at_end"] is True
    assert st["playlist_version"] == mgr.queue.view()[1]
    mgr.queue.remove(3)                     # the spot's own track
    mgr._on_backend_status(b, said)
    assert "resume" not in mgr.latest_status and mgr.spot() is None


def _ways_in() -> list:
    """A queue of every way in a slot can have on an output that opens files
    and streams alone: a file, a copy only in an HQPlayer's library, one no
    provider has, a file outside the library (HQPlayer's own playlist,
    adopted), a stream in hand, a stream still on its way."""
    slots = [QueueItem(track_id=f"t{i}", media_file_id=i,
                       source={"kind": "file", "path": f"/m/{i}.flac", "format": "FLAC"},
                       title=f"T{i}", artist="A") for i in range(1, 7)]
    slots[1].play = {"kind": "hqp", "uri": "hqplayer://library/2"}
    slots[2].play = {"kind": "unplayable", "reason": "no provider has it", "code": "not_found", "lane": True}
    slots[3].play = {"kind": "uri", "uri": "file:///D:/Elsewhere/4.flac"}
    slots[4].play = {"kind": "proxy", "token": "tok5", "lane": True}
    slots[5].play = {"kind": "pending"}
    return slots


GAPS = {2: "held in an HQPlayer's library", 3: "no provider has it", 4: "only an HQPlayer opens it"}


def test_the_browser_output_names_as_a_gap_the_very_slots_its_start_walks_past(monkeypatch):
    """B-471: a slot the browser's engine cannot open was walked past by its
    start while its gap() named none — Next stood live before an unreachable
    last slot and the step landed on the skip. The output's gap is what its
    start walks past: a start at a gap lands on the next slot it holds, a
    start at any other slot lands there; Next and `at_end` pass over the
    gaps."""
    import routers.settings as settings_router
    from playback.browser_backend import BrowserBackend
    monkeypatch.setattr(settings_router, "_read", lambda key: None)
    queue = CanonicalQueue()
    queue.replace(_ways_in())
    b = BrowserBackend(emit=lambda _b, _s: None, queue=queue)
    assert {s: b.gap(it) for s, it in enumerate(queue.snapshot(), 1) if b.gap(it) is not None} == GAPS
    for slot in range(1, 7):
        assert b._start_at(slot, play=False)
        assert (b._index == slot) == (slot not in GAPS), (slot, b._index)
    assert b._index == 6 and b._waiting_on is queue.item_at(6)
    assert [b.beside(queue.snapshot(), s, 1) for s in (1, 4)] == [5, 5]
    assert b._start_at(5, play=False) and b.previous() and b._index == 1     # back over the gaps
    assert b.previous() and b._index == 1                                     # the head: itself again
    queue.remove(6)
    assert b.beside(queue.snapshot(), 1, 1) == 5
    queue.remove(5)
    assert b.beside(queue.snapshot(), 1, 1) is None        # only gaps after it: the queue ends there


def test_a_renderer_names_as_a_gap_the_very_slots_its_load_walks_past(monkeypatch):
    """B-471 on a DLNA renderer, whose load walked past the same slots with
    no gap() either: a load from slot 1 tries each slot it holds in turn —
    the bytes of each refused here, so it walks on — passes over the gaps
    without asking, and waits on the stream still to come."""
    monkeypatch.setattr(streaming_service, "_proxy",
                        MediaProxy(port=0, advertised_host="127.0.0.1", file_token_key=b"test-key"))
    monkeypatch.setattr("playback.dlna_backend.stream_quality", lambda: "lossless")
    queue = CanonicalQueue()
    queue.replace(_ways_in())
    backend = DlnaBackend(emit=lambda b, s: None, queue=queue,
                          renderer={"udn": "uuid:stub", "name": "KANN_ULTRA",
                                    "location": "http://127.0.0.1:9/desc.xml"})
    backend._dmr = types.SimpleNamespace(is_subscribed=True, transport_state=None,
                                         volume_level=None, sink_protocol_info=[])
    tried = []

    async def refused(item, url, *, front):
        tried.append(queue.index_of(item))
        return None

    async def sent(*a, **kw):
        return None
    monkeypatch.setattr(backend, "_serve_ready", refused)
    monkeypatch.setattr(backend, "_avt", sent)
    assert {s: backend.gap(it) for s, it in enumerate(queue.snapshot(), 1)
            if backend.gap(it) is not None} == GAPS
    assert asyncio.run(backend._load_seq(1, halts=backend._halts, walked=WalkedPast())) is True
    assert tried == [s for s in range(1, 6) if s not in GAPS] == [1, 5]
    assert backend._parked == (queue.item_at(6), 0.0)                   # waits on the stream to come
    assert [backend.beside(queue.snapshot(), s, 1) for s in (1, 4)] == [5, 5]
    loaded = []
    monkeypatch.setattr(backend, "_load_and_play", lambda item, **kw: loaded.append(queue.index_of(item)))
    monkeypatch.setattr(backend, "_call_async", lambda _coro: True)
    for at in (5, 1):
        backend._index = at
        assert backend.previous()
    assert loaded == [1, 1]                                             # back over the gaps; the head itself
    monkeypatch.setattr(streaming_service, "_proxy", None)              # no media proxy: no stream is handed
    assert backend.gap(queue.item_at(5)) == "streaming is off on this node"


def test_no_playback_class_defines_a_method_twice():
    """Two slices that each add a method of one name to a class rebase onto
    each other without a conflict, and the later definition shadows the
    earlier in silence: a takeover's spot was left by another slice's method
    of the same name, with other arguments (ROON-COEX-4 on atlas-release,
    2026-11-12; before it `_heard`, `_rest_at`). No class of the playback
    package defines a method twice."""
    import ast
    import collections
    twice = {}
    for path in sorted((BACKEND / "playback").glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ClassDef):
                names = collections.Counter(f.name for f in node.body
                                            if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))
                                            and not any(isinstance(d, ast.Attribute) and d.attr in ("setter", "getter")
                                                        for d in f.decorator_list))
                twice.update({f"{path.name}:{node.name}.{name}": n for name, n in names.items() if n > 1})
    assert twice == {}


def test_the_machines_stop_waits_for_the_outputs_word_that_it_fell_silent(monkeypatch):
    """PI-POWER-1: before the agent stops the node — which lets the output go
    — what sounds is stopped by the node's own Stop and its stop settled at
    the output's word: let go while it sounded, HQPlayer's stop would be
    kept open, and dropped by the HQPlayer that starts again with the
    machine. The word is an event the Stop is followed by, never a look."""
    import threading
    from playback import tracker
    for name, value in (("_sounding", False), ("_heard_open", False), ("_heard_owed", None), ("_last_heard", None)):
        monkeypatch.setattr(tracker, name, value)
    # the listen's own bookkeeping (its history rows) is not this test's: the stretch of sound is
    monkeypatch.setattr(tracker, "_track_play_event", lambda *a, **k: None)
    monkeypatch.setattr(tracker, "behind_writes", lambda fn: None)
    mgr = PlaybackManager()
    mgr.lane.maintain = lambda: None
    persisted = []
    monkeypatch.setattr(mgr, "_schedule_persist", lambda: persisted.append(True))
    sent = []

    class _Output(_Stub):
        answers = True

        def stop(self):
            sent.append("Stop")
            if self.answers:
                threading.Timer(0.05, self._emit, args=(PlaybackStatus(state="stopped", queue_index=1),)).start()
            return True

    out = _Output(mgr._on_backend_status)
    assert mgr.stop_for_the_machine(1.0) is True and sent == []          # no output: nothing to stop
    mgr._active = out
    assert mgr.stop_for_the_machine(1.0) is True and sent == []          # silent already: no Stop sent
    out._emit(PlaybackStatus(state="playing", queue_index=1, position=12.0, length=200.0))
    assert tracker.sounding()
    assert mgr.stop_for_the_machine(5.0) is True
    assert sent == ["Stop"] and not tracker.sounding() and persisted      # its stop settled, kept with the queue
    # an output gone out of reach never says it: the act goes on after the bound
    out.answers = False
    out._emit(PlaybackStatus(state="playing", queue_index=1, position=13.0, length=200.0))
    assert mgr.stop_for_the_machine(0.2) is False and tracker.sounding()
    # one lent to a job is the job's: its own stop puts HQPlayer back
    sent.clear()
    monkeypatch.setattr(mgr, "_hold", {"job": "benchmark"})
    assert mgr.stop_for_the_machine(1.0) is True and sent == []
