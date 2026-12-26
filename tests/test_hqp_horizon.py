"""HQPlayer holds the queue up to its first slot still on its way — its
horizon (playback.hqp_backend, QUEUE-STREAM-DESIGN §3): a streamed slot is
in the queue from the tap, HQPlayer's playlist ends before it until its
stream lands, a landing there is an append at the playlist's end, and an
HQPlayer that plays out the last slot it holds waits on the horizon in the
node. On the fake HQPlayer of test_hqp_backend, the media proxy's lane and a
provider whose every fetch is held until the test lets it go."""

import sys
import threading
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

pytest.importorskip("sqlalchemy")

from test_hqp_backend import (FakeHqp, _attach, _holding_ticks, _item, _queue_stays_in_memory,  # noqa: F401,E402
                              _routes_on, _wait, fake, listens)
from hqplayer_client import PlaybackState  # noqa: E402
from playback import hqp_link as hl  # noqa: E402
from playback.manager import PlaybackManager  # noqa: E402
from playback.queue import QueueItem  # noqa: E402
from streaming import service as streaming_service  # noqa: E402
from streaming.base import (FetchedAudio, ProviderManifest, StreamProvider,  # noqa: E402
                            TrackQuery)


class _Held(StreamProvider):
    """Each track's fetch waits until the test lets it go — or the host
    cancels it: a provider that can stop (contract 3). One that waited its
    cancel out kept the proxy's one worker for 20 s from the track a test
    waited 15 s for, whenever a fetch nobody wanted any more had been
    claimed first."""
    manifest = ProviderManifest(id="held", name="Held", kind="direct_url", lossless=True)

    def __init__(self):
        self.gates: dict = {}
        self.fails: set = set()
        self._moved = threading.Condition()

    def gate(self, tid):
        return self.gates.setdefault(tid, threading.Event())

    def _wake(self):
        with self._moved:
            self._moved.notify_all()

    def fetch(self, query):
        from streaming.base import FetchCancelled, ProviderError, fetching
        gate, ctx = self.gate(query.track_id), fetching()
        forget = ctx.on_cancel(self._wake)
        try:
            with self._moved:
                if not self._moved.wait_for(lambda: gate.is_set() or ctx.cancelled.is_set(), 60):
                    raise ProviderError(f"the test never let {query.track_id} go")
        finally:
            forget()
        if ctx.cancelled.is_set() and not gate.is_set():
            raise FetchCancelled("nobody wants it any more")
        if query.track_id in self.fails:
            raise ProviderError("the provider has it no more")
        return FetchedAudio(data=b"fLaC" + b"\x00" * 4092, mime="audio/flac", lossless=True)

    def land(self, *tids):
        for t in tids:
            self.gate(t).set()
        self._wake()


def _streamed(n):
    return QueueItem(track_id=f"stream-{n}", media_file_id=None, source={"kind": "track"},
                     title=f"Stream {n}", artist="Artist", album="Album", album_id="alb",
                     duration_seconds=300.0)


@pytest.fixture
def lane(fake, monkeypatch):
    """The lane fed by the fake's media proxy: every streamed slot resolves at
    once to the held provider; every other slot opens as queued."""
    import routers.player as player
    from playback import substitute
    prov = _Held()
    proxy = streaming_service._proxy
    monkeypatch.setattr(streaming_service, "is_enabled", lambda: True)
    monkeypatch.setattr(streaming_service, "providers_preferred", lambda: [prov])
    monkeypatch.setattr(streaming_service, "providers_registered", lambda: True)
    monkeypatch.setattr(substitute, "native_plays", lambda items, output_id, endpoint_id: [
        substitute._stream_play(it) if it.source.get("kind") == "track" else None for it in items])
    monkeypatch.setattr(player, "_phantom_track_query", lambda tid, album_id=None: TrackQuery(
        artist="Artist", title=tid, album="Album", duration=300.0, track_id=tid, album_id=album_id))
    monkeypatch.setattr(player, "_resolve_waterfall", lambda queries: [[(prov, None)] for _ in queries])
    monkeypatch.setattr(player, "_refused_code", lambda tid: None)
    monkeypatch.setattr(hl.BuildWatch, "after", 0.3)
    return prov, proxy


def _manager(lane, monkeypatch, items):
    from playback import manager as manager_mod
    _prov, proxy = lane
    mgr = PlaybackManager()
    monkeypatch.setattr(manager_mod, "manager", mgr)
    monkeypatch.setattr(proxy, "track_ready_hooks", [lambda e: mgr.stream_landed(e.token, e.reshaped)])
    monkeypatch.setattr(proxy, "track_failed_hooks", [lambda e: mgr.stream_failed(e.token)])
    monkeypatch.setattr(proxy, "state_hooks", [])
    mgr.lane.attach(proxy)
    mgr.queue.replace(items)
    return mgr


def _playing(mgr, fake, monkeypatch, items):
    """HQPlayer attached, playing slot 1 of `items` at second 41."""
    m = _manager(*mgr, items) if isinstance(mgr, tuple) else mgr
    b = _attach(m)
    with fake._lock:
        fake.state, fake.track, fake.position = int(PlaybackState.PLAYING), 1, 41.0
    assert _wait(lambda: m._latest_status.get("state") == "playing")
    return m, b


def _previews(fake):
    return [u for u in fake.playlist if "/preview/" in u]


def test_streamed_slots_wait_behind_the_horizon_and_each_landing_is_an_append(fake, lane,
                                                                            monkeypatch):
    """B-124 on HQPlayer: an album streamed, then an owned one, both added to
    the end — the queue holds both in that order at once; HQPlayer's playlist
    ends before the first streamed slot until it lands, and each landing is a
    PlaylistAdd at its end, never a remove: the owned album goes in after the
    streamed one, never inside it."""
    prov, _proxy = lane
    mgr, b = _playing((lane, monkeypatch), fake, monkeypatch,
                      [_item(f"E:/Music/A/0{i}.flac", i) for i in (1, 2)])
    try:
        n = len(fake.commands)
        assert mgr.append([_streamed(3), _streamed(4)]) == 2
        assert mgr.append([_item("E:/Music/B/05.flac", 5), _item("E:/Music/B/06.flac", 6)]) == 2
        assert [it.track_id for it in mgr.queue.snapshot()] == [
            "track-1", "track-2", "stream-3", "stream-4", "track-5", "track-6"]
        assert fake.playlist == ["file:///E:/Music/A/01.flac", "file:///E:/Music/A/02.flac"]
        prov.land("stream-3")
        assert _wait(lambda: len(fake.playlist) == 3)
        assert len(_previews(fake)) == 1 and fake.playlist[:2] == [
            "file:///E:/Music/A/01.flac", "file:///E:/Music/A/02.flac"]
        prov.land("stream-4")
        assert _wait(lambda: len(fake.playlist) == 6)
        assert fake.playlist[4:] == ["file:///E:/Music/B/05.flac", "file:///E:/Music/B/06.flac"]
        assert not [c for c, _ in fake.commands[n:] if c in ("PlaylistRemove", "PlaylistClear", "Stop")]
        assert fake.state == int(PlaybackState.PLAYING) and fake.track == 1
        assert b._horizon is None and b.healthy()
    finally:
        prov.land("stream-3", "stream-4")
        b.shutdown()


def test_hqplayer_that_plays_out_the_last_slot_it_holds_waits_on_the_horizon(fake, lane,
                                                                           monkeypatch):
    """HQPlayer reaches its playlist's end before the horizon's stream lands:
    it stops; the start waits in the node on that slot — Now Playing
    "loading" it — and goes once the stream lands."""
    prov, _proxy = lane
    mgr, b = _playing((lane, monkeypatch), fake, monkeypatch,
                      [_item("E:/Music/A/01.flac", 1), _streamed(2)])
    try:
        with fake._lock:
            fake.position = fake.length - 3     # each Status read plays a second on
        assert _wait(lambda: mgr._latest_status.get("state") == "loading"
                     and mgr._latest_status.get("track_index") == 2), mgr._latest_status
        assert len(fake.playlist) == 1
        prov.land("stream-2")
        assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and fake.track == 2), \
            (fake.state, fake.track, fake.playlist)
        assert len(_previews(fake)) == 1
    finally:
        prov.land("stream-2")
        b.shutdown()


def test_next_on_the_last_slot_hqplayer_holds_waits_on_the_horizon_whether_or_not_it_landed(
        fake, lane, monkeypatch):
    """B-464: Next on the last slot HQPlayer holds, the horizon's stream
    landed and its append not yet made (the mutation that appends it waits
    its turn): HQPlayer's own Next was sent onto no entry, and refused. It
    is a tap on the horizon's row instead — a stream still on its way is
    waited for, one in hand is handed with the queue from it — and HQPlayer
    plays it."""
    prov, _proxy = lane
    mgr, b = _playing((lane, monkeypatch), fake, monkeypatch,
                      [_item("E:/Music/A/01.flac", 1), _streamed(2)])
    try:
        assert fake.playlist == ["file:///E:/Music/A/01.flac"]
        with mgr._mutate_lock:                          # the append behind the landing waits
            prov.land("stream-2")
            assert _wait(lambda: mgr.queue.item_at(2).opener().get("kind") == "proxy")
            assert b._horizon is mgr.queue.item_at(2)
            n = len(fake.commands)
            assert b.next()
            assert "Next" not in [c for c, _ in fake.commands[n:]]
        assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and fake.track >= 1
                     and "/preview/" in fake.playlist[fake.track - 1]), (fake.state, fake.track, fake.playlist)
        assert "Next" not in [c for c, _ in fake.commands[n:]]
    finally:
        prov.land("stream-2")
        b.shutdown()


def test_next_on_the_last_slot_hqplayer_holds_passes_over_a_horizon_whose_stream_failed(fake, lane,
                                                                                         monkeypatch):
    """The horizon's stream failed, and the step that mirrors its gap waits
    its turn behind a queue edit: Next on the last slot HQPlayer holds counts
    past it — here to the queue's end: nothing sent, nothing refused. A tap on
    the failed row was refused in its gap's words, the error toast B-464
    takes away."""
    prov, _proxy = lane
    mgr, b = _playing((lane, monkeypatch), fake, monkeypatch, [_item("E:/Music/A/01.flac", 1), _streamed(2)])
    try:
        assert fake.playlist == ["file:///E:/Music/A/01.flac"]
        with mgr._mutate_lock:                          # the horizon's mirror step waits
            prov.fails.add("stream-2")
            prov.land("stream-2")
            assert _wait(lambda: b.gap(mgr.queue.item_at(2)) is not None)
            assert b._layout().cut == 2
            n = len(fake.commands)
            assert b.next() is None
            assert not [c for c, _ in fake.commands[n:] if c in ("Next", "SelectTrack", "Play", "PlaylistClear")]
    finally:
        b.shutdown()


def test_next_right_after_hqplayers_own_advance_onto_the_last_slot_it_holds_waits_on_the_horizon(
        fake, lane, monkeypatch):
    """HQPlayer moved on by its own advance to the last slot it holds, the
    horizon's stream still on its way, and no tick has named it: Next, judged
    from where HQPlayer stands as its turn comes, is a tap on the horizon's
    row — a start that waits for the stream — where it did nothing."""
    prov, _proxy = lane
    mgr, b = _playing((lane, monkeypatch), fake, monkeypatch,
                      [_item("E:/Music/A/01.flac", 1), _item("E:/Music/A/02.flac", 2), _streamed(3)])
    try:
        assert fake.playlist == ["file:///E:/Music/A/01.flac", "file:///E:/Music/A/02.flac"]
        go = _holding_ticks(monkeypatch)
        try:
            with fake._lock:
                fake.track, fake.position = 2, 0.0
                fake._took()
            n = len(fake.commands)
            assert b.next() is True
            park = b._parked_now()
            assert park is not None and park.item is mgr.queue.item_at(3)
            assert "Next" not in [c for c, _ in fake.commands[n:]]
        finally:
            go.set()
    finally:
        prov.land("stream-3")
        b.shutdown()


def test_next_during_a_new_queues_hand_over_onto_a_stream_still_to_come_waits_on_it_and_plays_it(
        fake, lane, monkeypatch):
    """B-469: Next while a new queue is handed to HQPlayer, the only slot
    after its first one a stream still to come: the start is that slot's,
    carried out at the change's end as a tap on its row — waited for in the
    node, Now Playing "loading" it, HQPlayer stopped — and HQPlayer plays it
    once it lands. It answered "skipped" and played the first track."""
    prov, _proxy = lane
    mgr, b = _playing((lane, monkeypatch), fake, monkeypatch, [_item("E:/Music/A/01.flac", 1)])
    try:
        fake.service["PlaylistAdd"] = 0.4
        n = len(fake.commands)
        loading = threading.Thread(target=lambda: mgr.replace_queue(
            [_item("E:/Music/B/01.flac", 11), _streamed(2)], play=True), daemon=True)
        loading.start()
        assert _wait(lambda: b._inflight is not None, 5)
        assert b.next() is True
        loading.join(10)
        assert not loading.is_alive()
        assert _wait(lambda: mgr._latest_status.get("state") == "loading"
                     and mgr._latest_status.get("track_index") == 2), mgr._latest_status
        assert fake.playlist == ["file:///E:/Music/B/01.flac"] and fake.state != int(PlaybackState.PLAYING)
        prov.land("stream-2")
        assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and fake.track >= 1
                     and "/preview/" in fake.playlist[fake.track - 1]), (fake.state, fake.track, fake.playlist)
        assert _wait(lambda: mgr._latest_status.get("track_index") == 2), mgr._latest_status
    finally:
        prov.land("stream-2")
        b.shutdown()


def test_next_during_a_new_order_onto_a_stream_that_landed_meanwhile_plays_it(fake, lane, monkeypatch):
    """B-469, the stream landed: Next while a new order is handed to
    HQPlayer, the only slot after the playing track a stream that landed
    meanwhile, its append waiting behind the new order — the start is that
    slot's, and HQPlayer plays it, where the track played on."""
    prov, _proxy = lane
    mgr, b = _playing((lane, monkeypatch), fake, monkeypatch,
                      [_item("E:/Music/A/01.flac", 1), _item("E:/Music/A/02.flac", 2), _streamed(3)])
    player_router = _routes_on(monkeypatch, mgr)
    releases = [fake.hold(c) for c in ("PlaylistRemove", "PlaylistAdd", "PlaylistClear")]
    stream = mgr.queue.item_at(3)
    try:
        assert fake.playlist == ["file:///E:/Music/A/01.flac", "file:///E:/Music/A/02.flac"]
        reorder = threading.Thread(target=lambda: player_router.reorder(
            player_router.ReorderRequest(order=["track-1", "stream-3", "track-2"])), daemon=True)
        reorder.start()
        assert _wait(lambda: b._inflight is not None, 5)
        prov.land("stream-3")
        assert _wait(lambda: stream.opener().get("kind") == "proxy")
        assert b._inflight is not None and b._horizon is stream
        assert b.next() is True
        for release in releases:
            release()
        reorder.join(10)
        assert not reorder.is_alive()
        assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and fake.track >= 1
                     and "/preview/" in fake.playlist[fake.track - 1]), (fake.state, fake.track, fake.playlist)
        assert _wait(lambda: mgr._latest_status.get("track_index") == 2), mgr._latest_status
    finally:
        for release in releases:
            release()
        b.shutdown()


def test_next_at_a_spot_before_a_stream_still_to_come_moves_the_spot_onto_it(fake, lane, monkeypatch):
    """HQPlayer stopped at a spot on slot 1; slot 2's stream is still on its
    way, so HQPlayer holds no entry for it. The status says a track follows
    (`at_end` false: the slot will be held), and Next moves the spot onto it
    as onto any slot — no command, nothing sounds — where it did nothing
    under a Next the page showed live (B-464)."""
    prov, _proxy = lane
    mgr = _manager(lane, monkeypatch, [_item("E:/Music/A/01.flac", 1), _streamed(2)])
    with fake._lock:
        fake.state, fake.track = int(PlaybackState.STOPPED), 1
    b = _attach(mgr)
    try:
        b.resume_at(1, 0.0)
        assert _wait(lambda: (mgr._latest_status.get("resume") or {}).get("index") == 1
                     and mgr._latest_status.get("state") == "stopped"), mgr._latest_status
        assert mgr.queue.item_at(2).opener().get("kind") == "pending"
        assert mgr.latest_status["at_end"] is False
        n = len(fake.commands)
        assert b.next() is True
        assert _wait(lambda: (mgr._latest_status.get("resume") or {}).get("index") == 2), mgr._latest_status
        assert mgr.latest_status["at_end"] is True
        assert not [c for c, _ in fake.commands[n:] if c in ("SelectTrack", "Play", "Next", "PlaylistClear")]
    finally:
        prov.land("stream-2")
        b.shutdown()


def test_a_streamed_album_played_waits_on_slot_one_and_hqplayer_takes_it_as_it_lands(fake, lane,
                                                                                  monkeypatch):
    """Play on a streamed album: every slot in the queue at once, HQPlayer's
    playlist emptied, the play waiting on slot 1; its landing is handed and
    started, the next landing appended behind it."""
    prov, _proxy = lane
    mgr = _manager(lane, monkeypatch, [_item("E:/Music/A/01.flac", 1)])
    b = _attach(mgr)
    try:
        assert _wait(lambda: fake.playlist == ["file:///E:/Music/A/01.flac"])
        added, _gen = mgr.replace_queue([_streamed(1), _streamed(2)], play=True)
        assert added == 2 and fake.playlist == []
        assert _wait(lambda: mgr._latest_status.get("state") == "loading"
                     and mgr._latest_status.get("track_index") == 1), mgr._latest_status
        prov.land("stream-1")
        assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and fake.track == 1), \
            (fake.state, fake.playlist)
        assert len(fake.playlist) == 1
        prov.land("stream-2")
        assert _wait(lambda: len(_previews(fake)) == 2)
        assert fake.track == 1
    finally:
        prov.land("stream-1", "stream-2")
        b.shutdown()


def test_a_slot_whose_stream_fails_is_walked_past_and_hqplayer_takes_what_follows(fake, lane,
                                                                               monkeypatch):
    prov, _proxy = lane
    mgr, b = _playing((lane, monkeypatch), fake, monkeypatch,
                      [_item("E:/Music/A/01.flac", 1), _streamed(2), _item("E:/Music/A/03.flac", 3)])
    try:
        assert fake.playlist == ["file:///E:/Music/A/01.flac"]
        prov.fails.add("stream-2")
        prov.land("stream-2")
        assert _wait(lambda: fake.playlist == ["file:///E:/Music/A/01.flac",
                                               "file:///E:/Music/A/03.flac"]), fake.playlist
        assert b.gap(mgr.queue.item_at(2)) is not None
        assert mgr.playlist()["tracks"][1]["stream"] == {"state": "failed", "reason": "unknown"}
    finally:
        b.shutdown()


def test_a_play_next_of_a_streamed_track_takes_the_held_part_after_the_playing_one_away(
        fake, lane, monkeypatch):
    """Play next of a streamed track before the horizon: it is the horizon
    now — what HQPlayer held after the playing slot leaves its playlist, and
    comes back behind the track once it lands."""
    prov, _proxy = lane
    mgr, b = _playing((lane, monkeypatch), fake, monkeypatch,
                      [_item(f"E:/Music/A/0{i}.flac", i) for i in (1, 2, 3)])
    try:
        mgr._latest_status = {**mgr._latest_status, "track_index": 1}
        assert mgr.append([_streamed(9)], "next") == 1
        assert [it.track_id for it in mgr.queue.snapshot()] == [
            "track-1", "stream-9", "track-2", "track-3"]
        assert fake.playlist == ["file:///E:/Music/A/01.flac"]
        assert fake.state == int(PlaybackState.PLAYING) and fake.track == 1
        prov.land("stream-9")
        assert _wait(lambda: len(fake.playlist) == 4)
        assert fake.playlist[2:] == ["file:///E:/Music/A/02.flac", "file:///E:/Music/A/03.flac"]
        assert "/preview/" in fake.playlist[1]
    finally:
        prov.land("stream-9")
        b.shutdown()


def test_removing_the_horizons_slot_hands_hqplayer_what_lay_behind_it(fake, lane, monkeypatch):
    prov, proxy = lane
    mgr, b = _playing((lane, monkeypatch), fake, monkeypatch,
                      [_item("E:/Music/A/01.flac", 1), _streamed(2), _item("E:/Music/A/03.flac", 3)])
    try:
        assert _wait(lambda: (mgr.queue.item_at(2).play or {}).get("token"))
        tok = mgr.queue.item_at(2).play["token"]
        assert mgr.remove(2, "stream-2")
        assert _wait(lambda: fake.playlist == ["file:///E:/Music/A/01.flac",
                                               "file:///E:/Music/A/03.flac"]), fake.playlist
        assert proxy._peek(tok) is None                 # its fetch cancelled at the source
        assert b._horizon is None
    finally:
        prov.land("stream-2")
        b.shutdown()


def test_a_tap_beyond_the_horizon_hands_hqplayer_the_queue_from_that_slot(fake, lane, monkeypatch):
    """A tap on an owned slot past a streamed one still on its way: HQPlayer
    is handed the queue afresh from the tapped slot, the stream left out
    behind the playhead, and plays it."""
    prov, _proxy = lane
    mgr, b = _playing((lane, monkeypatch), fake, monkeypatch,
                      [_item("E:/Music/A/01.flac", 1), _streamed(2), _item("E:/Music/A/03.flac", 3)])
    try:
        assert fake.playlist == ["file:///E:/Music/A/01.flac"]
        assert b.select(3, "track-3")
        assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and fake.track == 2
                     and fake.playlist == ["file:///E:/Music/A/01.flac", "file:///E:/Music/A/03.flac"]), \
            (fake.state, fake.track, fake.playlist)
        assert _wait(lambda: mgr._latest_status.get("track_index") == 3)
    finally:
        prov.land("stream-2")
        b.shutdown()


def test_an_owned_m4a_and_a_cue_slice_are_prepared_by_the_lane_in_the_queues_order(fake, lane,
                                                                                  monkeypatch):
    """An owned album HQPlayer cannot open as it is — an m4a, a CUE slice
    whose cut is not on disk — is committed whole at once, and each such slot
    waits behind the horizon until the lane has made its transcode or its
    cut, in the queue's order: never one slow transcode inside a mirror."""
    from playback import substitute
    from streaming import transcode
    prov, proxy = lane
    made = {"cut": threading.Event()}

    class _Transcoder(_Held):
        manifest = ProviderManifest(id="local", name="Local", kind="transcode", lossless=True)

        def download(self, path):
            self.gate(path).wait(20)
            return FetchedAudio(data=b"fLaC" + b"\x01" * 2048, mime="audio/flac", lossless=True)
    xcode = _Transcoder()
    monkeypatch.setattr(substitute, "_local_transcoder", lambda: xcode)
    monkeypatch.setattr(substitute, "native_plays", lambda items, output_id, endpoint_id: [
        substitute._prepared(it, None) for it in items])
    monkeypatch.setattr(transcode, "cut_cached", lambda path, start, end: made["cut"].is_set())

    def cut(path, start, end, tags):
        made["cut"].wait(20)
        return "/tmp/cut.flac"
    monkeypatch.setattr(transcode, "flac_slice_path_for_file", cut)
    album = [_item("E:/Music/A/01.flac", 1), _item("E:/Music/A/02.m4a", 2, fmt="M4A"),
             _item("E:/Music/A/disc.flac", 3, cue_start=0.0, cue_end=200.0)]
    mgr, b = _playing((lane, monkeypatch), fake, monkeypatch, album)
    try:
        assert fake.playlist == ["file:///E:/Music/A/01.flac"]
        assert mgr.queue.item_at(2).opener()["kind"] == "pending"
        xcode.land("/music/A/02.m4a")
        assert _wait(lambda: len(fake.playlist) == 2), fake.playlist
        assert "/preview/" in fake.playlist[1]
        made["cut"].set()
        assert _wait(lambda: len(fake.playlist) == 3), fake.playlist
        assert "/file/" in fake.playlist[2]
        # the transcode is an owned slot's way in, never a stream of a provider's
        assert mgr.queue.item_at(2).stream_token is None
        assert mgr.playlist()["tracks"][1].get("stream") is None
    finally:
        xcode.land("/music/A/02.m4a")
        made["cut"].set()
        b.shutdown()


def _held_uris(b):
    return len(b._layout().handed)


def test_a_stream_landing_behind_the_playhead_is_no_slot_hqplayer_holds(fake, lane, monkeypatch):
    """H2: a tap past a slot still on its way hands HQPlayer the queue from
    the tapped slot; that slot's stream landing afterwards is never counted
    as one HQPlayer holds — the layout stays its playlist — and a tap on it
    hands HQPlayer the queue from it, which plays it."""
    prov, _proxy = lane
    mgr, b = _playing((lane, monkeypatch), fake, monkeypatch,
                      [_item("E:/Music/A/01.flac", 1), _streamed(2), _item("E:/Music/A/03.flac", 3)])
    try:
        assert b.select(3, "track-3")
        assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and fake.track == 2)
        prov.land("stream-2")
        assert _wait(lambda: mgr.queue.item_at(2).opener()["kind"] == "proxy")
        assert _wait(lambda: mgr._latest_status.get("track_index") == 3)
        assert _held_uris(b) == len(fake.playlist) == 2
        assert b.gap(mgr.queue.item_at(2)) is None              # nothing wrong with it
        assert b.select(2, "stream-2")
        assert _wait(lambda: fake.state == int(PlaybackState.PLAYING)
                     and "/preview/" in (fake.playlist[fake.track - 1] if fake.track else "")), \
            (fake.state, fake.track, fake.playlist)
        assert _held_uris(b) == len(fake.playlist) == 3
    finally:
        prov.land("stream-2")
        b.shutdown()


def test_a_tap_on_a_slot_still_on_its_way_behind_the_playhead_waits_and_plays_it(fake, lane,
                                                                               monkeypatch):
    prov, _proxy = lane
    mgr, b = _playing((lane, monkeypatch), fake, monkeypatch,
                      [_item("E:/Music/A/01.flac", 1), _streamed(2), _item("E:/Music/A/03.flac", 3)])
    try:
        assert b.select(3, "track-3")
        assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and fake.track == 2)
        assert _wait(lambda: mgr._latest_status.get("track_index") == 3)
        assert b.select(2, "stream-2")
        assert _wait(lambda: mgr._latest_status.get("state") == "loading"
                     and mgr._latest_status.get("track_index") == 2), mgr._latest_status
        prov.land("stream-2")
        assert _wait(lambda: fake.state == int(PlaybackState.PLAYING)
                     and "/preview/" in (fake.playlist[fake.track - 1] if fake.track else "")), \
            (fake.state, fake.track, fake.playlist)
    finally:
        prov.land("stream-2")
        b.shutdown()


def test_a_new_order_behind_a_late_slot_removes_none_of_what_hqplayer_holds(fake, lane, monkeypatch):
    """A slot left behind the playhead whose stream came since (late) is no
    entry HQPlayer holds: a new order of what follows the playing slot keeps
    every entry before it, and the layout stays HQPlayer's playlist."""
    import routers.player as player
    prov, _proxy = lane
    mgr, b = _playing((lane, monkeypatch), fake, monkeypatch,
                      [_streamed(1)] + [_item(f"E:/Music/A/0{i}.flac", i) for i in (2, 3, 4, 5)])
    monkeypatch.setattr(player, "manager", mgr)
    try:
        assert b.select(3, "track-3")
        assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and len(fake.playlist) == 4
                     and fake.track == 2), (fake.state, fake.track, fake.playlist)
        assert _wait(lambda: mgr._latest_status.get("track_index") == 3)
        prov.land("stream-1")
        assert _wait(lambda: mgr.queue.item_at(1).opener()["kind"] == "proxy")
        player.reorder(player.ReorderRequest(order=["stream-1", "track-2", "track-3", "track-5",
                                                    "track-4"]))
        assert fake.playlist == ["file:///E:/Music/A/02.flac", "file:///E:/Music/A/03.flac",
                                 "file:///E:/Music/A/05.flac", "file:///E:/Music/A/04.flac"]
        assert len(b._layout().handed) == len(fake.playlist)
        assert fake.track == 2 and fake.state == int(PlaybackState.PLAYING)
    finally:
        prov.land("stream-1")
        b.shutdown()


def test_a_new_queue_hqplayer_did_not_take_leaves_the_horizon_and_its_landing_to_the_old(
        fake, lane, monkeypatch):
    """A tap on a new queue that does not commit (HQPlayer busy) while the old
    queue's horizon lands: the old queue keeps its horizon, the landing is no
    late slot, and HQPlayer is handed it at its playlist's end."""
    prov, _proxy = lane
    mgr, b = _playing((lane, monkeypatch), fake, monkeypatch,
                      [_item("E:/Music/A/01.flac", 1), _streamed(2), _item("E:/Music/A/03.flac", 3)])
    try:
        real = b._afresh
        old = mgr.queue.item_at(2)

        def busy(*a, **k):
            prov.land("stream-2")
            assert _wait(lambda: old.opener()["kind"] == "proxy")
            raise hl.Dropped("a newer intent came first")
        monkeypatch.setattr(b, "_afresh", busy)
        # The landing's append waits for the queue behind the tap and moves
        # the horizon on once it has it: held until what the tap left is read
        read, step = threading.Event(), mgr.mirror_step
        monkeypatch.setattr(mgr, "mirror_step", lambda backend, s: (read.wait(10), step(backend, s))[1])
        with pytest.raises(hl.Dropped):
            mgr.replace_queue([_item("E:/Music/C/01.flac", 31)], play=True)
        monkeypatch.setattr(b, "_afresh", real)
        assert b._horizon is old and not b._late
        read.set()
        assert _wait(lambda: len(fake.playlist) == 3), fake.playlist
        assert "/preview/" in fake.playlist[1] and b._horizon is None
    finally:
        read.set()
        prov.land("stream-2")
        b.shutdown()


@pytest.mark.parametrize("why", ["a restart", "a track it missed"])
def test_a_tap_that_waits_for_its_stream_is_not_dropped_by_a_hand_back(fake, lane, monkeypatch, why):
    """HQPlayer rests stopped; a tap on a streamed slot waits for its bytes
    ("loading"). HQPlayer restarts, or is to get back a track it missed: the
    queue handed back before they land would be newer than the tap. They
    land, and the track tapped plays."""
    monkeypatch.setattr(hl, "CIRCUIT_COOLDOWN_S", 0.0)
    prov, _proxy = lane
    mgr = _manager(lane, monkeypatch,
                   [_item(f"E:/Music/A/0{i}.flac", i) for i in (1, 2, 3)] + [_streamed(4)])
    with fake._lock:
        fake.state, fake.track = int(PlaybackState.STOPPED), 1
    b = _attach(mgr)
    try:
        assert _wait(lambda: mgr._latest_status.get("state") == "stopped")
        assert b.select(4, "stream-4")
        assert _wait(lambda: mgr._latest_status.get("state") == "loading"), mgr._latest_status
        if why == "a restart":
            fake.restart()
        else:
            with fake._lock:
                fake.playlist.pop()
            b.lose_mirror("HQPlayer took 0 of 1 appended tracks")
        n = len(fake.commands)
        assert _wait(lambda: sum(c == "Status" for c, _ in fake.commands[n:]) >= 6), fake.commands[n:]
        assert mgr._latest_status.get("state") == "loading" and b._parked_now() is not None
        assert b._spot_at() is None, b._spot_at()
        prov.land("stream-4")
        assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and fake.track == 4
                     and "/preview/" in fake.playlist[3], timeout=20), (fake.state, fake.track, fake.playlist)
    finally:
        prov.land("stream-4")
        b.shutdown()


def test_a_tap_whose_stream_has_landed_is_not_dropped_by_a_hand_back(fake, lane, monkeypatch):
    """The bytes a tap waited for are in, and its start is on its way: no more
    a start that waits, not yet one HQPlayer was sent. The queue is due back
    at HQPlayer, which rests stopped: it waits for that start too."""
    prov, _proxy = lane
    mgr = _manager(lane, monkeypatch,
                   [_item(f"E:/Music/A/0{i}.flac", i) for i in (1, 2, 3)] + [_streamed(4)])
    with fake._lock:
        fake.state, fake.track = int(PlaybackState.STOPPED), 1
    b = _attach(mgr)
    start, met, go = b._start_parked, threading.Event(), threading.Event()

    def held(park):
        met.set()
        assert go.wait(30)
        start(park)
    monkeypatch.setattr(b, "_start_parked", held)
    try:
        assert _wait(lambda: mgr._latest_status.get("state") == "stopped")
        assert b.select(4, "stream-4")
        assert _wait(lambda: mgr._latest_status.get("state") == "loading"), mgr._latest_status
        with fake._lock:
            fake.playlist.pop()
        prov.land("stream-4")
        assert met.wait(20)
        n = len(fake.commands)
        b.lose_mirror("HQPlayer took 0 of 1 appended tracks")
        b.poke()
        assert _wait(lambda: sum(c == "Status" for c, _ in fake.commands[n:]) >= 6), fake.commands[n:]
        assert "Stop" not in [c for c, _ in fake.commands[n:]], fake.commands[n:]
        go.set()
        assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and fake.track == 4
                     and "/preview/" in fake.playlist[3], timeout=20), (fake.state, fake.track, fake.playlist)
    finally:
        go.set()
        prov.land("stream-4")
        b.shutdown()


@pytest.mark.parametrize("at_hqplayer", ["playing", "stopped"])
def test_a_new_order_while_a_tap_waits_for_its_stream_leaves_the_tap(fake, lane, monkeypatch, at_hqplayer):
    """A tap on a streamed slot waits for its bytes ("loading"), and a new
    order of the queue is made: the slot it is planned around is the one that
    waits, not one HQPlayer reads. Nothing goes to HQPlayer for it, and the
    track tapped plays as its bytes land, in the new order."""
    prov, _proxy = lane
    items = [_item(f"E:/Music/A/0{i}.flac", i) for i in (1, 2, 3)] + [_streamed(4)]
    if at_hqplayer == "playing":
        mgr, b = _playing((lane, monkeypatch), fake, monkeypatch, items)
    else:
        mgr = _manager(lane, monkeypatch, items)
        with fake._lock:
            fake.state, fake.track = int(PlaybackState.STOPPED), 1
        b = _attach(mgr)
        assert _wait(lambda: mgr._latest_status.get("state") == "stopped")
    pr = _routes_on(monkeypatch, mgr)
    try:
        assert b.select(4, "stream-4")
        assert _wait(lambda: mgr._latest_status.get("state") == "loading"), mgr._latest_status
        n = len(fake.commands)
        pr.reorder(pr.ReorderRequest(order=["track-2", "track-1", "stream-4", "track-3"]))
        assert "Stop" not in [c for c, _ in fake.commands[n:]], fake.commands[n:]
        prov.land("stream-4")
        assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and fake.track == 3
                     and "/preview/" in fake.playlist[2] and b._mirror == "step", timeout=20), (
            fake.state, fake.track, fake.playlist, b._mirror)
        assert [u.rsplit("/", 1)[-1] for u in fake.playlist if "/preview/" not in u] == [
            "02.flac", "01.flac", "03.flac"], fake.playlist
    finally:
        prov.land("stream-4")
        b.shutdown()


@pytest.mark.parametrize("fails", [False, True], ids=["lands", "fails"])
@pytest.mark.parametrize("at_hqplayer", ["playing", "stopped"])
def test_a_radio_begun_while_a_tap_waits_for_its_stream_keeps_its_track(fake, lane, monkeypatch, at_hqplayer, fails):
    """A tap on a streamed slot waits for its bytes ("loading") and the radio
    begins: the tapped track is its seed. What HQPlayer plays meanwhile plays
    out as the node's own, nothing behind it, and the tapped track starts as
    its bytes land, the radio behind it — or the radio, where its stream
    fails. Till 2026-12-26 the wait was taken for lost to another app, and
    nothing ever started."""
    prov, _proxy = lane
    items = [_item(f"E:/Music/A/0{i}.flac", i) for i in (1, 2)] + [_streamed(3), _item("E:/Music/A/04.flac", 4)]
    if at_hqplayer == "playing":
        mgr, b = _playing((lane, monkeypatch), fake, monkeypatch, items)
    else:
        mgr = _manager(lane, monkeypatch, items)
        with fake._lock:
            fake.state, fake.track = int(PlaybackState.STOPPED), 1
        b = _attach(mgr)
        assert _wait(lambda: mgr._latest_status.get("state") == "stopped")
    try:
        assert b.select(3, "stream-3")
        assert _wait(lambda: mgr._latest_status.get("state") == "loading"), mgr._latest_status
        mgr.clear_for_radio(lambda: None, station=lambda: None)
        assert mgr.append([_item("E:/Music/R/01.flac", 51)]) == 1
        fake.world.reads(4)
        assert (mgr._latest_status.get("state"), mgr._latest_status.get("track_index")) == ("loading", 1), (
            mgr._latest_status)
        if at_hqplayer == "playing":
            assert fake.state == int(PlaybackState.PLAYING) and fake.playlist == ["file:///E:/Music/A/01.flac"]
        if fails:
            prov.fails.add("stream-3")
        prov.land("stream-3")
        plays = "/R/01.flac" if fails else "/preview/"
        assert _wait(lambda: fake.state == int(PlaybackState.PLAYING) and 1 <= fake.track <= len(fake.playlist)
                     and plays in fake.playlist[fake.track - 1] and b._mirror == "step", timeout=20), (
            fake.state, fake.track, fake.playlist, b._mirror)
        assert fake.playlist[-1] == "file:///E:/Music/R/01.flac"
        assert [it.track_id for it in mgr.queue.snapshot()] == ["stream-3", "track-51"]
    finally:
        prov.land("stream-3")
        b.shutdown()


@pytest.mark.parametrize("road", ["reach_changed", "rebind_files"])
def test_a_tap_that_waits_for_a_stream_goes_on_its_file_once_that_is_here_again(fake, lane, monkeypatch, road):
    """Track 3's folder is away: it opens as a stream still to come, and a tap
    on it waits. Its file is here again — its folder back, or found by the end
    of a scan — before any stream landed: the tap goes on the file at once."""
    from playback import queue as queue_mod, substitute
    here = []
    monkeypatch.setattr(substitute, "native_plays", lambda items, output_id, endpoint_id: [
        substitute._stream_play(it) if it.track_id == "track-3" and not here else None for it in items])
    monkeypatch.setattr(queue_mod, "rebind_origins", lambda items: [None] * len(items))
    monkeypatch.setattr(queue_mod, "_file_lengths", lambda items: {})
    prov, _proxy = lane
    files = [_item(f"E:/Music/A/0{i}.flac", i) for i in (1, 2, 3)]
    mgr = _manager(lane, monkeypatch, files)
    mgr, b = _playing(mgr, fake, monkeypatch, files)
    try:
        assert b.select(3, "track-3")
        assert _wait(lambda: mgr._latest_status.get("state") == "loading"), mgr._latest_status
        assert mgr.queue.item_at(3).opener()["kind"] == "pending" and fake.track == 1
        park = b._parked_now()
        getattr(mgr, road)()                    # nothing here changed: the tap waits on
        n = len(fake.commands)
        assert _wait(lambda: sum(c == "Status" for c, _ in fake.commands[n:]) >= 3), fake.commands[n:]
        assert park is not None and b._parked_now() is park, b._parked_now()
        here.append(1)
        getattr(mgr, road)()
        assert mgr.queue.item_at(3).opener()["kind"] == "file"
        assert _wait(lambda: fake.track == 3 and fake.state == int(PlaybackState.PLAYING), timeout=20), (
            mgr._latest_status, fake.playlist)
        assert b._parked is None and fake.playlist == [f"file:///E:/Music/A/0{i}.flac" for i in (1, 2, 3)]
    finally:
        prov.land("track-3")
        b.shutdown()
