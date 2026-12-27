"""The queue re-read for each output (playback.substitute, QueueItem.play):
the origin of a slot never changes, the way in does — and the fetch lane's
queue side: a streamed slot's stream resolved and fetched in the QUEUE's
order, a lead window from the playing slot, landed or failed on its slot,
cancelled when the slot leaves."""

import sys
import threading
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

pytest.importorskip("sqlalchemy")
from playback.base import SlotPlays   # noqa: E402
from playback.queue import CanonicalQueue, QueueItem   # noqa: E402
from streaming.base import (FetchedAudio, ProviderManifest, Refused,  # noqa: E402
                            StreamProvider, TrackQuery)
from streaming.proxy import MediaProxy   # noqa: E402


def _held(n, endpoint=7):
    return QueueItem(track_id=f"held-{n}", media_file_id=None,
                     source={"kind": "hqp", "path": f"/media/x/{n}.flac", "format": "FLAC",
                             "endpoint": endpoint},
                     title=f"Held {n}", artist="A")


def _file(n):
    return QueueItem(track_id=f"file-{n}", media_file_id=n,
                     source={"kind": "file", "path": f"E:/Music/{n}.flac", "format": "FLAC"},
                     title=f"File {n}", artist="A")


def _track(n):
    return QueueItem(track_id=f"t-{n}", media_file_id=None, source={"kind": "track"},
                     title=f"Track {n}", artist="A", album="Alb", album_id="alb")


def test_reresolve_and_swap_play_keep_the_origin_and_bump_the_version():
    q = CanonicalQueue()
    q.replace([_file(1), _held(2)])
    v = q.version
    pending = q.reresolve(lambda items: [None if it.source["kind"] == "file" else {"kind": "pending"}
                                         for it in items])
    assert (pending, q.version) == (1, v + 1)
    assert q.item_at(1).opener() is q.item_at(1).source
    assert q.item_at(2).opener() == {"kind": "pending"}
    assert q.payload()["tracks"][1]["play"] == "pending"

    held = q.item_at(2)
    assert not q.swap_play(held, {"kind": "pending"}, {"kind": "proxy", "token": "t1"})  # not the same dict
    v = q.version
    assert q.swap_play(held, held.play, {"kind": "pending", "token": "t1"}, bump=False)
    assert q.version == v                                # the lane's own mark moves no version
    assert q.swap_play(held, held.play, {"kind": "proxy", "token": "t1"})
    assert q.version == v + 1 and held.source["kind"] == "hqp"   # the origin never changes
    row = q.payload()["tracks"][1]
    assert (row["play"], row["preview"], row["track_id"]) == ("proxy", True, "held-2")
    assert held.stream_token == "t1"
    # the lane's landing reaches a substituted slot as it reaches a queued stream
    assert q.refresh_proxy_items("t1", provider="youtube", duration_seconds=200.0)
    assert (held.provider, held.duration_seconds) == ("youtube", 200.0)
    # an item that left the queue lands nothing
    assert not q.swap_play(_held(9), None, {"kind": "proxy", "token": "zz"})
    # a way in that is a stream no more: what the stream told of itself goes
    assert q.swap_play(held, held.play, {"kind": "unplayable", "reason": "x"})
    assert (held.provider, held.stream_token) == (None, None)


def test_reresolve_reads_outside_the_queues_lock_and_lands_as_a_read_of_the_reach_does():
    """B-243: the re-read of every slot an output makes (an HQPlayer's
    mirroring, an attach) asks the database, and on HQPlayer the disk — a
    CUE slice's cut is a stat of its image's source — so it runs outside the
    queue's lock: its readers never wait on it. What it read lands as a
    read_ways_in does (B-150): a slot the lane settled meanwhile is read
    again, a slot that joined meanwhile is read too, one a later read landed
    on keeps that read, and the held slot is never read."""
    q = CanonicalQueue()
    held, settled, later, kept = _held(1), _held(2), _held(3), _file(4)
    q.replace([held, settled, later, kept])
    joined = _held(5)
    reads, free = [], []
    newer = {}

    def probe():
        # another thread: the lock is an RLock, its holder's own thread
        # would take it again whatever
        took = q._lock.acquire(timeout=1.0)
        if took:
            q._lock.release()
        free.append(took)

    def resolve(items):
        reader = threading.Thread(target=probe)
        reader.start()
        reader.join()
        reads.append([it.track_id for it in items])
        if len(reads) == 1:
            # meanwhile: the lane lands on a slot, a slot joins, and a read
            # of the reach begun after this one lands first
            assert q.swap_play(settled, settled.play, {"kind": "proxy", "token": "landed"}, bump=False)
            q.append([joined])
            newer["read"] = q.read_ways_in(lambda it: it is later, lambda its: [{"kind": "proxy", "token": "newer"}])
            assert q.reread(newer["read"])[0] == [later]
        return [{"kind": "pending", "for": it.track_id} for it in items]
    held.play = {"kind": "proxy", "token": "sounding"}
    before = q.read_ways_in(lambda it: True, lambda its: [{"kind": "proxy", "token": "stale"} for _ in its])
    v = q.version
    pending = q.reresolve(resolve, hold=held)
    assert free and all(free), "read under the queue's lock"
    assert reads[0] == ["held-2", "held-3", "file-4"]
    assert sorted(reads[1]) == ["held-2", "held-5"]      # the landed slot again, and the one that joined
    assert len(reads) == 2
    assert held.play == {"kind": "proxy", "token": "sounding"}         # the held slot: never read
    assert settled.play == {"kind": "pending", "for": "held-2"}         # read again after the landing
    assert later.play == {"kind": "proxy", "token": "newer"}            # the later read stands
    assert kept.play == {"kind": "pending", "for": "file-4"}
    assert joined.play == {"kind": "pending", "for": "held-5"}
    assert pending == 3 and q.version > v
    # a read of the reach begun before the re-read lands on none of what the
    # re-read read; the held slot it may still owe (the output's to follow)
    changed, owed, raced = q.reread(before, hold=held)
    assert (changed, owed, raced) == ([], True, [])


def test_a_rebind_with_no_output_attached_is_read_again_by_the_attach_under_way():
    """A slot's file leaves the library while an output's attach reads every
    slot — the switch's own moment, no output attached (PlaybackManager.
    rebind_files): the rebind clears its way in, and the attach reads it again
    for the output it attaches, never leaves it cleared. Liveness rides the
    re-read: a read for an output detached meanwhile lands nothing."""
    q = CanonicalQueue()
    kept, gone = _file(1), _file(2)
    q.replace([kept, gone])
    reads = []

    def resolve(items):
        reads.append([it.track_id for it in items])
        if len(reads) == 1:
            assert q.rebind(lambda its: [{"source": {"kind": "track"}, "media_file_id": None}
                                         if it is gone else None for it in its], None) == [gone]
        return [{"kind": "pending", "for": it.track_id} for it in items]
    assert q.reresolve(resolve) == 2
    assert reads == [["file-1", "file-2"], ["file-2"]]
    assert gone.play == {"kind": "pending", "for": "file-2"}

    alive = [True]

    def detached_meanwhile(items):
        alive[0] = False
        return [{"kind": "proxy", "token": "old"} for _ in items]
    v = q.version
    assert q.reresolve(detached_meanwhile, live=lambda: alive[0]) == 0
    assert q.version == v and kept.play == {"kind": "pending", "for": "file-1"}


def test_a_streamed_slot_is_a_preview_row_from_the_tap_with_its_state():
    q = CanonicalQueue()
    q.replace([_file(1), _track(2)])
    rows = q.payload(states=lambda: [{"index": 2, "track_id": "t-2", "state": "buffering",
                                      "progress": 0.4}])["tracks"]
    assert rows[1]["preview"] is True and rows[1]["stream"] == {"state": "buffering", "progress": 0.4}
    assert "stream" not in rows[0]


class _Gated(StreamProvider):
    """Every fetch waits for its title to be released; the order the lane
    asks in is recorded."""
    manifest = ProviderManifest(id="gated", name="Gated", kind="direct_url", lossless=False)

    def __init__(self):
        self.gates, self.asked = {}, []
        self.cv = threading.Condition()
        self.refuse: dict = {}

    def fetch(self, query):
        with self.cv:
            self.asked.append(query.track_id)
            self.cv.notify_all()
        self.gates.setdefault(query.track_id, threading.Event()).wait(10)
        if query.track_id in self.refuse:
            raise Refused(self.refuse[query.track_id], "refused")
        return FetchedAudio(data=b"fLaC" + b"\x00" * 64, mime="audio/flac")

    def release(self, *tids):
        for t in tids:
            self.gates.setdefault(t, threading.Event()).set()

    def wait_asked(self, n):
        with self.cv:
            assert self.cv.wait_for(lambda: len(self.asked) >= n, timeout=10), self.asked


@pytest.fixture
def lane(monkeypatch):
    """A Lane on a real MediaProxy (no port) and a gated provider; the
    resolve answers every track with that provider at once."""
    from playback.substitute import Lane
    import routers.player as player
    from streaming import service as streaming_service
    prov = _Gated()
    proxy = MediaProxy(port=0, advertised_host="127.0.0.1", file_token_key=b"k")
    monkeypatch.setattr(streaming_service, "is_enabled", lambda: True)
    monkeypatch.setattr(streaming_service, "providers_preferred", lambda: [prov])
    monkeypatch.setattr(streaming_service, "providers_registered", lambda: True)
    monkeypatch.setattr(streaming_service, "get_proxy", lambda: proxy)
    monkeypatch.setattr(player, "_phantom_track_query", lambda tid, album_id=None: TrackQuery(
        artist="A", title=tid, album="Alb", duration=100.0, track_id=tid, album_id=album_id))
    monkeypatch.setattr(player, "_resolve_waterfall",
                        lambda queries: [[] if q.track_id.endswith("nowhere") else [(prov, None)]
                                         for q in queries])
    monkeypatch.setattr(player, "_refused_code", lambda tid: None)
    from streaming import demo
    monkeypatch.setattr(demo, "consumed", lambda track_ids: set())     # no listen spent
    q = CanonicalQueue()
    told = {"ready": [], "failed": [], "changed": 0}
    anchor = {"slot": 1}
    ln = Lane(q, lambda item: told["ready"].append(q.index_of(item)), lambda: anchor["slot"],
              lambda: told.__setitem__("changed", told["changed"] + 1),
              lambda item, index, code: told["failed"].append((index, code)))
    ln.attach(proxy)

    def settle():
        ln.maintain()
    return ln, q, prov, proxy, told, anchor, settle


def _wait(pred, timeout=10):
    import time
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


def _native(q):
    from playback.substitute import native_plays
    q.reresolve(lambda items: native_plays(items, "browser", None))


def test_the_lane_fetches_the_window_in_the_queues_order_and_lands_on_the_slots(lane, monkeypatch):
    from playback import substitute
    monkeypatch.setattr(substitute, "db_query", lambda sql, params: [])
    ln, q, prov, proxy, told, anchor, settle = lane
    q.replace([_track(n) for n in range(1, 8)])
    _native(q)
    assert all(it.opener() == {"kind": "pending"} for it in q.snapshot())
    settle()
    prov.wait_asked(1)
    assert prov.asked == ["t-1"]
    # waiting is never buffering: the rows say which one runs
    assert _wait(lambda: [s["state"] for s in ln.slots()][:3] == ["buffering", "waiting", "waiting"])
    prov.release("t-1")
    assert _wait(lambda: 1 in told["ready"])
    assert q.item_at(1).opener()["kind"] == "proxy" and q.item_at(1).stream_token
    prov.wait_asked(2)
    for n in range(2, 6):
        prov.release(f"t-{n}")
    assert _wait(lambda: sorted(told["ready"]) == [1, 2, 3, 4, 5])
    # the window is the playing slot and LEAD after it: slot 6 waits
    assert prov.asked == ["t-1", "t-2", "t-3", "t-4", "t-5"]
    assert q.item_at(6).opener() == {"kind": "pending"}
    assert [s["state"] for s in ln.slots()] == ["ready"] * 5 + ["waiting"] * 2
    # the playhead moves: the window follows
    anchor["slot"] = 3
    settle()
    prov.wait_asked(6)
    prov.release("t-6", "t-7")
    assert _wait(lambda: sorted(told["ready"]) == [1, 2, 3, 4, 5, 6, 7])


def test_a_moved_slot_is_fetched_in_its_new_order(lane, monkeypatch):
    from playback import substitute
    monkeypatch.setattr(substitute, "db_query", lambda sql, params: [])
    ln, q, prov, proxy, told, anchor, settle = lane
    q.replace([_track(n) for n in range(1, 6)])
    _native(q)
    settle()
    prov.wait_asked(1)                    # slot 1 fetches; 2..5 resolved, waiting
    assert _wait(lambda: all((it.play or {}).get("token") for it in q.snapshot()))
    items = q.snapshot()
    q.reorder([items[0], items[4], items[1], items[2], items[3]])   # t-5 moved nearer
    settle()
    prov.release("t-1")
    prov.wait_asked(2)
    assert prov.asked[1] == "t-5"
    prov.release("t-2", "t-3", "t-4", "t-5")
    assert _wait(lambda: len(told["ready"]) == 5)
    assert prov.asked == ["t-1", "t-5", "t-2", "t-3", "t-4"]


def test_a_removed_slot_cancels_its_own_fetch_and_one_never_begun_is_never_fetched(lane, monkeypatch):
    from playback import substitute
    monkeypatch.setattr(substitute, "db_query", lambda sql, params: [])
    ln, q, prov, proxy, told, anchor, settle = lane
    q.replace([_track(n) for n in range(1, 4)])
    _native(q)
    settle()
    prov.wait_asked(1)
    assert _wait(lambda: all((it.play or {}).get("token") for it in q.snapshot()))
    buffering, waiting = q.item_at(1), q.item_at(2)
    tok1, tok2 = buffering.play["token"], waiting.play["token"]
    q.remove(2)                           # the waiting one
    q.remove(1)                           # the buffering one
    ln.prune()
    assert proxy._peek(tok1) is None and proxy._peek(tok2) is None
    prov.release("t-1")                   # its download returns: discarded
    prov.wait_asked(2)
    assert prov.asked == ["t-1", "t-3"]   # t-2 never fetched; the lane went on to t-3
    prov.release("t-3")
    assert _wait(lambda: q.item_at(1).opener()["kind"] == "proxy")
    assert told["ready"] == [1]


def test_a_failed_slot_says_why_and_a_track_queued_twice_waits_for_one_fetch(lane, monkeypatch):
    from playback import substitute
    monkeypatch.setattr(substitute, "db_query", lambda sql, params: [])
    ln, q, prov, proxy, told, anchor, settle = lane
    twice = _track(1)
    q.replace([_track(1), QueueItem(track_id="t-nowhere", media_file_id=None,
                                    source={"kind": "track"}, title="x"), twice, _track(4)])
    _native(q)
    prov.refuse["t-4"] = "region"
    settle()
    assert _wait(lambda: (2, "nowhere") in told["failed"])
    assert q.item_at(2).opener()["kind"] == "unplayable"
    prov.release("t-1", "t-4")
    assert _wait(lambda: (4, "region") in told["failed"])
    assert _wait(lambda: q.item_at(1).opener()["kind"] == "proxy"
                 and q.item_at(3).opener()["kind"] == "proxy")
    assert q.item_at(1).play["token"] == q.item_at(3).play["token"]
    assert prov.asked.count("t-1") == 1
    states = {s["index"]: s for s in ln.slots()}
    assert (states[2]["state"], states[2]["reason"]) == ("failed", "nowhere")
    assert (states[4]["state"], states[4]["reason"]) == ("failed", "region")


def test_a_streams_way_in_is_kept_across_every_reread(lane, monkeypatch):
    """A mirroring, an output switch: the stream the lane brought a slot is
    every output's, never asked for again."""
    from playback import substitute
    monkeypatch.setattr(substitute, "db_query", lambda sql, params: [])
    ln, q, prov, proxy, told, anchor, settle = lane
    q.replace([_track(1)])
    _native(q)
    settle()
    prov.release("t-1")
    assert _wait(lambda: q.item_at(1).opener()["kind"] == "proxy")
    landed = q.item_at(1).play
    _native(q)
    from playback.substitute import native_plays
    q.reresolve(lambda items: native_plays(items, "hqplayer", 3))
    assert q.item_at(1).play is landed


def test_a_streamed_slot_survives_a_restart_as_its_identity(monkeypatch):
    """F9: a slot that is the track itself is persisted as that — its way in
    (a token of this process) left behind — and restored as a stream to come
    again; a queued stream of the old kind is not kept."""
    from playback.manager import PlaybackManager
    from routers import settings as settings_router
    monkeypatch.setattr(CanonicalQueue, "read_covers", lambda self: None)     # no library here
    stored = {}
    monkeypatch.setattr(settings_router, "_write", lambda key, value: stored.__setitem__(key, value))
    monkeypatch.setattr(settings_router, "_read", lambda key: stored.get(key))
    mgr = PlaybackManager()
    landed = _track(1)
    landed.play, landed.provider = {"kind": "proxy", "token": "dead", "lane": True}, "youtube"
    old = QueueItem(track_id="p", media_file_id=None, source={"kind": "proxy", "token": "t"},
                    title="old", preview=True)
    mgr.queue.replace([landed, _track(2), old])
    mgr._persist_queue()
    items = stored["player.queue"]["items"]
    assert [d["track_id"] for d in items] == ["t-1", "t-2"]
    assert all(d["play"] is None and d["provider"] is None for d in items)
    after = PlaybackManager()
    after._restore_persisted_queue()
    assert [it.source for it in after.queue.snapshot()] == [{"kind": "track"}] * 2
    from playback.substitute import native_plays
    from playback import substitute
    monkeypatch.setattr(substitute, "db_query", lambda sql, params: [])
    after.queue.reresolve(lambda its: native_plays(its, "browser", None))
    assert [it.opener() for it in after.queue.snapshot()] == [{"kind": "pending"}] * 2


def test_a_browser_start_waiting_on_its_stream_follows_its_slot_through_queue_edits(monkeypatch):
    """A tap on a streamed slot over a track that plays parks on it until its
    stream lands; an append, or a removal before it, meanwhile keeps the wait
    on that slot — and the landing still starts it. (Over silence the tab waits
    for the stream itself: tests/test_browser_output.py.)"""
    import routers.settings as settings_router
    from playback.browser_backend import BrowserBackend
    from playback.manager import PlaybackManager
    monkeypatch.setattr(settings_router, "_read", lambda key: None)
    mgr = PlaybackManager()
    monkeypatch.setattr(mgr, "_schedule_persist", lambda: None)
    monkeypatch.setattr(mgr.lane, "maintain", lambda: None)   # the stream lands when the test says
    b = BrowserBackend(emit=mgr._on_backend_status, queue=mgr.queue)
    mgr._active = b
    b._channel = object()                     # a tab holds the output
    pushed = []
    monkeypatch.setattr(b, "_push", pushed.append)
    first = _track(1)
    first.play = {"kind": "pending"}
    mgr.queue.replace([_file(8), _file(9), first])
    assert b._start_at(2, play=True) and b._start_at(3, play=True)
    assert (b._state, b._pending_play_index) == ("loading", 3)
    mgr.append([_file(10)])                   # "Add to end" while it waits
    assert (b._state, b._pending_play_index) == ("loading", 3)
    assert mgr.remove(1)                      # a removal before it
    assert (b._index, b._pending_play_index) == (2, 2)
    for slot in (1, 2):                       # the track that sounds, the one that waits
        with pytest.raises(SlotPlays):
            mgr.remove(slot)
    mgr.queue.swap_play(first, first.play, {"kind": "proxy", "token": "t", "lane": True})
    b.slot_ready(2)
    loads = [d for d in pushed if d.get("cmd") == "load"]
    assert loads and loads[-1]["play"] is True and loads[-1]["queue_index"] == 2


def test_with_streaming_off_a_streamed_slot_says_so_and_comes_back_when_it_is_up(lane, monkeypatch):
    """M1: off is said on the row, never kept: a re-read of the way in, or
    streaming coming up (revive), asks for the stream again."""
    from playback import substitute
    from streaming import service as streaming_service
    monkeypatch.setattr(substitute, "db_query", lambda sql, params: [])
    ln, q, prov, proxy, told, anchor, settle = lane
    up = {"on": False}
    monkeypatch.setattr(streaming_service, "is_enabled", lambda: up["on"])
    q.replace([_track(1)])
    _native(q)
    settle()
    assert q.item_at(1).opener()["code"] == "off" and told["failed"] == [(1, "off")]
    _native(q)
    assert q.item_at(1).opener() == {"kind": "pending"}       # a re-read asks again
    settle()
    up["on"] = True
    ln.revive()
    prov.release("t-1")
    assert _wait(lambda: q.item_at(1).opener()["kind"] == "proxy")


def test_bytes_adopted_from_ram_tell_the_slot_what_they_are(lane, monkeypatch):
    """H1: a slot whose track is in RAM already (a re-queued album) lands at
    once — told its provider, as any landing is: the demo ledger reads it."""
    from playback import substitute
    import routers.player as player
    monkeypatch.setattr(substitute, "db_query", lambda sql, params: [])
    ln, q, prov, proxy, told, anchor, settle = lane

    class _Other(StreamProvider):
        manifest = ProviderManifest(id="other", name="Other", kind="direct_url", lossless=True)

        def fetch(self, query):
            return FetchedAudio(data=b"fLaC" + b"\x00" * 64, mime="audio/flac", lossless=True)
    other = _Other()
    monkeypatch.setattr(player, "_resolve_waterfall", lambda queries: [[(other, None)] for _ in queries])
    q.replace([_track(1)])
    _native(q)
    settle()
    assert _wait(lambda: q.item_at(1).opener()["kind"] == "proxy")
    again = _track(1)
    q.append([again])
    _native(q)
    settle()
    assert _wait(lambda: again.opener()["kind"] == "proxy")
    assert again.play["token"] != q.item_at(1).play["token"]
    assert again.provider == "other"


def test_a_cue_slice_to_cut_for_hqplayer_starts_the_media_proxy_it_is_cut_on(monkeypatch):
    """H3: the cut is the lane's, on the media proxy's worker — a node with
    streaming off has none yet: the slot's way in starts it."""
    from playback import substitute
    from streaming import service as streaming_service
    from streaming import transcode
    started = []
    monkeypatch.setattr(transcode, "cut_cached", lambda path, start, end: False)
    monkeypatch.setattr(streaming_service, "ensure_proxy", lambda: started.append(1))
    cue = QueueItem(track_id="c", media_file_id=5,
                    source={"kind": "file", "path": "E:/Music/disc.flac", "format": "FLAC",
                            "cue_start": 0.0, "cue_end": 100.0}, title="C")
    assert substitute._prepared(cue, None)["prepare"] == "cut" and started == [1]

    def gone():
        raise RuntimeError("media port in use")
    monkeypatch.setattr(streaming_service, "ensure_proxy", gone)
    assert substitute._prepared(cue, None) is None        # the mirror cuts it, as it can


def test_a_browser_wait_whose_slot_landed_as_an_edit_went_starts_and_holds_no_wait(monkeypatch):
    """Round 3: the start a queue edit makes of a wait whose stream landed
    meanwhile leaves no wait behind — a tab that reconnects later starts
    nothing from it."""
    import routers.settings as settings_router
    from playback.browser_backend import BrowserBackend
    from playback.manager import PlaybackManager
    monkeypatch.setattr(settings_router, "_read", lambda key: None)
    mgr = PlaybackManager()
    monkeypatch.setattr(mgr, "_schedule_persist", lambda: None)
    monkeypatch.setattr(mgr.lane, "maintain", lambda: None)
    b = BrowserBackend(emit=mgr._on_backend_status, queue=mgr.queue)
    mgr._active = b
    b._channel = object()
    monkeypatch.setattr(b, "_push", lambda d: None)
    first = _track(1)
    first.play = {"kind": "pending"}
    mgr.queue.replace([_file(8), _file(9), first])
    assert b._start_at(2, play=True) and b._start_at(3, play=True)
    mgr.queue.swap_play(first, first.play, {"kind": "proxy", "token": "t", "lane": True})
    assert mgr.remove(1)                  # the edit goes before the lane's word
    assert (b._index, b._pending_play_index, b._state) == (2, None, "playing")
